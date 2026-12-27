"""Bounded manual refresh of the owner Garmin and Google runtimes."""

from __future__ import annotations

import json
from collections.abc import Sequence
from contextlib import ExitStack
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, timedelta
from enum import StrEnum
from time import monotonic_ns, perf_counter_ns, process_time_ns
from typing import Any
from zoneinfo import ZoneInfo

from alembic.util.exc import CommandError
from sqlalchemy.exc import SQLAlchemyError

from healthcheck.collection_policy import (
    CollectionPolicyStatus,
    collection_policy_path,
    resolve_collection_policy,
)
from healthcheck.config import Settings
from healthcheck.db.engine import database_readiness, ingestion_database
from healthcheck.external_runtime_lock import (
    ExternalRuntimeOperationBusyError,
    ExternalRuntimeOperationLock,
    ExternalRuntimeOperationLockError,
)
from healthcheck.garmin.auth import GarminAuthService
from healthcheck.garmin.personal_fitness_age import refresh_for_owner as refresh_fitness_age
from healthcheck.garmin.sync import (
    GarminIncrementalSync,
    GarminPhaseTiming,
    GarminSyncReport,
    GarminSyncStatus,
    compute_sync_window,
    validate_sync_date,
    validate_trailing_window_days,
)
from healthcheck.garmin.training import TRAINING_CONTRACT_VERSION, GarminTrainingSync
from healthcheck.google.auth import GoogleAuthService
from healthcheck.google.contracts import GoogleQueryMode, GoogleStream
from healthcheck.google.skin_temperature import STREAM as TEMPERATURE_STREAM
from healthcheck.google.steps import StepsPlan, acquire_steps
from healthcheck.google.steps_refresh import (
    MAX_REFRESH_DATES,
    STEPS_REFRESH_CONTRACT,
    StepsRefreshProgress,
    activate_steps_refresh,
)
from healthcheck.google.sync import (
    PRODUCTION_SYNC_SURFACES,
    GoogleHrPhaseTiming,
    GoogleRunKind,
    GoogleStepsPhaseTiming,
    GoogleSyncAttempt,
    GoogleSyncReport,
    GoogleSyncStatus,
    _owner_heart_rate_day_refresh,
    _roll_up_status,
    _SyncAuthContext,
    inclusive_to_exclusive_end,
    parse_data_source_family,
    parse_google_streams,
    parse_query_mode,
    run_google_refresh,
    validate_inclusive_window,
)
from healthcheck.runtime import RuntimePaths, resolve_runtime_paths
from healthcheck.source_freshness import POLICY_VERSION
from healthcheck.source_freshness_consumer import (
    read_consumer_freshness_projection_from_database,
)

OWNER_REFRESH_CONTRACT_VERSION = "healthcheck-owner-refresh-v1"
OWNER_REFRESH_STEPS_CONTRACT_VERSION = "healthcheck-owner-refresh-v2"
OWNER_REFRESH_STEPS_CATCHUP_CONTRACT_VERSION = "healthcheck-owner-refresh-v3"
# Fixed Steps acquisition/catch-up policy, bound to persisted progress; not the owner clock.
OWNER_REFRESH_STEPS_SELECTION_ZONE = "Europe/Moscow"
FRESHNESS_EVALUATION_FAILED_REASON = "freshness_evaluation_failed"

# Fixed second Google layer required by R05 account_wearables_sleep_observations_v1.
OWNER_REFRESH_GOOGLE_WEARABLES_SLEEP_STREAMS: tuple[str, ...] = ("sleep",)
OWNER_REFRESH_GOOGLE_WEARABLES_SLEEP_QUERY_MODE = "reconcile"
OWNER_REFRESH_GOOGLE_WEARABLES_SLEEP_FAMILY = "google-wearables"
# The normal bounded refresh consumes up to 40 pages. Each resumed refresh
# revalidates one head page, then consumes up to 39 continuation pages. Two
# continuation rounds therefore complete a synthetic 82-page daily acceptance
# window while retaining the existing per-call provider caps.
OWNER_REFRESH_GOOGLE_HEART_RATE_CONTINUATION_ROUNDS = 2


class OwnerRefreshStatus(StrEnum):
    """Combined outcome of one bounded multi-step owner refresh."""

    SUCCEEDED = "succeeded"
    PARTIAL = "partial"
    FAILED = "failed"
    REAUTH_REQUIRED = "reauth_required"


class OwnerRefreshRuntimeError(ValueError):
    """The requested path is not an already-established Health-Check runtime."""

    def __init__(self, error_code: str) -> None:
        super().__init__(error_code)
        self.error_code = error_code


class OwnerRefreshBusyError(ExternalRuntimeOperationBusyError):
    """Another owner refresh currently holds the same-profile lock."""


class OwnerRefreshPolicyError(ValueError):
    """The persisted collection policy blocks or invalidates this refresh request."""

    def __init__(self, error_code: str) -> None:
        super().__init__(error_code)
        self.error_code = error_code


class OwnerRefreshLock(ExternalRuntimeOperationLock):
    """Shared runtime lock with the owner-refresh overlap contract preserved."""

    busy_error_type = OwnerRefreshBusyError

    def __init__(self, paths: RuntimePaths) -> None:
        super().__init__(paths, allow_reentrant=False)

    def __enter__(self) -> OwnerRefreshLock:
        try:
            super().__enter__()
        except ExternalRuntimeOperationLockError as exc:
            raise OwnerRefreshRuntimeError("runtime_lock_unavailable") from exc
        return self


def require_established_runtime(settings: Settings) -> RuntimePaths:
    """Validate an existing profile without creating any runtime paths."""

    paths = resolve_runtime_paths(settings)
    if not paths.root.is_dir():
        raise OwnerRefreshRuntimeError("runtime_missing")
    if not paths.config.is_file() or not paths.database.is_file():
        raise OwnerRefreshRuntimeError("runtime_not_established")
    try:
        readiness = database_readiness(paths)
    except (OSError, SQLAlchemyError) as exc:
        raise OwnerRefreshRuntimeError("runtime_not_established") from exc
    if not readiness["ready"]:
        raise OwnerRefreshRuntimeError("runtime_not_established")
    return paths


@dataclass(frozen=True, slots=True)
class OwnerRefreshReport:
    """Privacy-safe summary for one manual Garmin/Training and dual-Google refresh."""

    status: OwnerRefreshStatus
    as_of: str
    window_start: str
    window_end: str
    trailing_window_days: int
    garmin: GarminSyncReport
    garmin_training: dict[str, Any]
    google: GoogleSyncReport
    google_wearables_sleep: GoogleSyncReport
    freshness: dict[str, Any]
    timing: dict[str, Any] = field(default_factory=dict)

    google_steps: dict[str, Any] | None = None
    garmin_fitness_age: str | None = None
    google_temperature: str | None = None

    def as_dict(self) -> dict[str, Any]:
        result = {
            "contract_version": OWNER_REFRESH_CONTRACT_VERSION,
            "operation": "owner-refresh",
            "refresh": {
                "status": self.status.value,
                "as_of": self.as_of,
                "window_start": self.window_start,
                "window_end": self.window_end,
                "trailing_window_days": self.trailing_window_days,
            },
            "garmin": self.garmin.as_dict(),
            "garmin_training": dict(self.garmin_training),
            "google": self.google.as_dict(),
            "google_wearables_sleep": self.google_wearables_sleep.as_dict(),
            "freshness": self.freshness,
            "timing": self.timing,
            "privacy": {
                "raw_values_emitted": False,
                "private_identifiers_emitted": False,
                "tokens_emitted": False,
                "health_timestamps_emitted": False,
                "page_tokens_emitted": False,
                "string_encoded_numerics_logged_as_values": False,
            },
        }

        if self.google_steps is not None:
            result["contract_version"] = (
                OWNER_REFRESH_STEPS_CATCHUP_CONTRACT_VERSION
                if self.google_steps.get("mode") == "catchup"
                else OWNER_REFRESH_STEPS_CONTRACT_VERSION
            )
            result["google_steps"] = self.google_steps
        if self.google_temperature is not None:
            result["google_temperature"] = {"status": self.google_temperature}
        if self.garmin_fitness_age is not None:
            result["garmin_fitness_age"] = {"status": self.garmin_fitness_age}
        return result

    def to_json(self) -> str:
        return json.dumps(self.as_dict(), ensure_ascii=True, indent=2, sort_keys=True) + "\n"


def _freshness_evaluation_failed_projection() -> dict[str, str]:
    """Describe a consumer-level freshness read failure without inventing scope states."""

    return {
        "policy_version": POLICY_VERSION,
        "state": "unavailable",
        "reason_code": FRESHNESS_EVALUATION_FAILED_REASON,
    }


def _elapsed_milliseconds(started_at_ns: int) -> int:
    """Return one non-negative integer duration from the monotonic clock."""

    return max(0, (monotonic_ns() - started_at_ns) // 1_000_000)


def _google_timing_counts(report: object) -> dict[str, int | None]:
    """Extract only sanitized request/page counters when a report exposes them."""

    request_count = getattr(report, "request_count", None)
    if type(request_count) is not int or request_count < 0:
        request_count = None
    attempts = getattr(report, "attempts", None)
    page_counts = (
        [getattr(attempt, "page_count", None) for attempt in attempts]
        if isinstance(attempts, Sequence)
        else None
    )
    page_count = (
        sum(page_counts)
        if page_counts is not None
        and all(type(value) is int and value >= 0 for value in page_counts)
        else None
    )
    return {"request_count": request_count, "page_count": page_count}


def _aggregate_google_timing_counts(
    reports: Sequence[object],
) -> dict[str, int | None]:
    """Aggregate counters when every completed report supplies that counter."""

    summaries = [_google_timing_counts(report) for report in reports]
    result: dict[str, int | None] = {}
    for name in ("request_count", "page_count"):
        values = [summary[name] for summary in summaries]
        result[name] = (
            sum(values) if all(type(value) is int and value >= 0 for value in values) else None
        )
    return result


def _combined_status(
    *statuses: GarminSyncStatus | GoogleSyncStatus | str,
) -> OwnerRefreshStatus:
    """Combine required refresh sub-step statuses into one owner outcome.

    Status contract:
    - REAUTH_REQUIRED if any required step needs reauthentication;
    - SUCCEEDED only when every required step is SUCCEEDED or EMPTY;
    - PARTIAL when at least one required step succeeded/empty and another did not;
    - FAILED when no required step succeeded/empty.
    """

    values = tuple(status.value if isinstance(status, StrEnum) else status for status in statuses)
    if "reauth_required" in values:
        return OwnerRefreshStatus.REAUTH_REQUIRED

    good = {
        GarminSyncStatus.SUCCEEDED.value,
        GarminSyncStatus.EMPTY.value,
        GoogleSyncStatus.SUCCEEDED.value,
        GoogleSyncStatus.EMPTY.value,
    }
    if all(status in good for status in values):
        return OwnerRefreshStatus.SUCCEEDED

    if any(status in good for status in values):
        return OwnerRefreshStatus.PARTIAL
    return OwnerRefreshStatus.FAILED


def _steps_operational_status(report: dict[str, Any]) -> str:
    """Map acquisition evidence without treating generic access failures as consent."""
    error = report.get("auth_error")
    if (
        isinstance(error, dict)
        and error.get("error_class") == "authentication"
        and error.get("error_code") in {"scope_required", "scope_unexpected", "invalid_grant"}
    ):
        return "reauth_required"
    return {"observed": "succeeded", "rejected": "partial"}.get(report.get("status"), "failed")


def _run_steps_catchup(
    settings: Settings, progress: StepsRefreshProgress, *, as_of: date,
    phase_timing: GoogleStepsPhaseTiming,
) -> dict[str, Any]:
    """Run an oldest-first finite acquisition batch; never claim coverage."""
    selected = progress.dates(as_of)
    attempts: list[dict[str, Any]] = []
    auth = GoogleAuthService(settings, include_steps=True)
    request_count = refresh_count = 0
    stop_status = None
    progress_unavailable = False
    for day in selected:
        if stop_status is not None:
            attempts.append({"requested_date": day.isoformat(), "status": "not_run",
                             "reason": "earlier_date_unsuccessful"})
            continue
        acquisition = acquire_steps(
            settings, StepsPlan(day), auth_service=auth, refresh_progress=progress,
            phase_timing=phase_timing,
        )
        request_count += acquisition["request_count"]
        refresh_count += int(acquisition.get("auth_refresh_attempted", False))
        status = _steps_operational_status(acquisition)
        attempt = {"requested_date": day.isoformat(), "status": status,
                   "acquisition": acquisition}
        attempts.append(attempt)
        if status == "succeeded":
            try:
                progress = activate_steps_refresh(settings, as_of=as_of)
            except (OSError, SQLAlchemyError, ValueError):
                # A successful acquisition with an unreadable receipt is not a
                # license to guess a cursor or continue to another date.
                status = "failed"
                attempt.update(status=status, reason="steps_catchup_progress_unavailable")
                progress_unavailable = True
        if status != "succeeded":
            stop_status = status
    pending = None if progress_unavailable else max(0, (as_of - progress.next_date).days)
    status = stop_status or ("partial" if pending else "succeeded")
    return {
        "contract_version": STEPS_REFRESH_CONTRACT, "mode": "catchup",
        "as_of": as_of.isoformat(), "selection_zone": OWNER_REFRESH_STEPS_SELECTION_ZONE,
        "activation_floor": progress.activation_floor.isoformat(),
        "selected_dates": [day.isoformat() for day in selected],
        "status": status, "attempts": attempts,
        "request_count": request_count, "startup_refresh_count": refresh_count,
        "attempted_date_count": sum(item["status"] != "not_run" for item in attempts),
        "next_pending_date": (
            progress.next_date.isoformat() if pending else None
        ),
        "pending_date_count": pending,
        "pending_end": (as_of - timedelta(days=1)).isoformat() if pending else None,
        "progress_available": not progress_unavailable,
        "coverage": "unknown", "pagination": "unknown", "finality": "unknown",
        "source_family": "google-wearables",
        "limits": {"max_dates": MAX_REFRESH_DATES, "max_data_requests": 21,
                   "max_startup_refreshes": 7, "max_steps_http_requests": 28},
    }


def _safe_garmin_training_report(report: dict[str, Any]) -> dict[str, Any]:
    """Keep only the accepted Garmin Training sync's sanitized summary fields."""

    valid_statuses = {"succeeded", "partial", "failed", "reauth_required"}
    status = report.get("status")
    safe_status = status if isinstance(status, str) and status in valid_statuses else "failed"
    safe = {
        "contract_version": TRAINING_CONTRACT_VERSION,
        "status": safe_status,
        "status_historical_backfill": False,
        "raw_values_emitted": False,
        "private_identifiers_emitted": False,
    }
    for key in ("request_count", "readiness_requested_days", "inserted_count", "updated_count"):
        value = report.get(key)
        if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
            safe[key] = value
    return safe


def _resumable_heart_rate_attempt(report: GoogleSyncReport) -> GoogleSyncAttempt | None:
    """Return the sole bounded page-ceiling HR attempt eligible to continue."""

    if report.status is not GoogleSyncStatus.PARTIAL:
        return None
    attempts = [item for item in report.attempts if item.stream == "heart_rate"]
    if len(attempts) != 1:
        return None
    attempt = attempts[0]
    error = attempt.error
    if (
        attempt.status is not GoogleSyncStatus.PARTIAL
        or not attempt.resume_cursor_present
        or error is None
        or error.error_class != "budget"
        or error.error_code != "page_ceiling"
    ):
        return None
    return attempt


def _consolidate_google_refresh_reports(
    reports: Sequence[GoogleSyncReport],
) -> GoogleSyncReport:
    """Keep one normal report while folding bounded HR continuation evidence."""

    if not reports:
        raise ValueError("at least one Google refresh report is required")
    primary = reports[0]
    if len(reports) == 1:
        return primary
    primary = replace(
        primary, auth=reports[-1].auth or primary.auth,
        auth_recovery=reports[-1].auth_recovery or primary.auth_recovery,
    )
    total_request_count = sum(report.request_count for report in reports)
    hr_indexes = [
        index for index, attempt in enumerate(primary.attempts) if attempt.stream == "heart_rate"
    ]
    if len(hr_indexes) != 1:
        return primary
    hr_index = hr_indexes[0]
    hr_attempts = [
        report.attempts[0]
        for report in reports[1:]
        if len(report.attempts) == 1 and report.attempts[0].stream == "heart_rate"
    ]
    if not hr_attempts:
        continuation = reports[-1]
        if continuation.status is GoogleSyncStatus.REAUTH_REQUIRED:
            abort_reason = continuation.abort_reason or continuation.status.value
            return replace(
                primary,
                status=GoogleSyncStatus.REAUTH_REQUIRED,
                request_count=total_request_count,
                abort_reason=abort_reason,
            )
        if continuation.status not in {
            GoogleSyncStatus.SUCCEEDED,
            GoogleSyncStatus.EMPTY,
        }:
            abort_reason = continuation.abort_reason or continuation.status.value
            return replace(
                primary,
                request_count=total_request_count,
                abort_reason=abort_reason,
            )
        return replace(primary, request_count=total_request_count)
    # Keep attempt counters scoped to their final provider operation so the
    # existing per-call cap remains visibly true. The enclosing report's
    # request_count is the honest aggregate across the normal call and bounded
    # continuation calls.
    consolidated = hr_attempts[-1]
    attempts = list(primary.attempts)
    attempts[hr_index] = consolidated
    abort_reason = next(
        (report.abort_reason for report in reversed(reports) if report.abort_reason is not None),
        primary.abort_reason,
    )
    return replace(
        primary,
        status=_roll_up_status(attempts, abort_reason),
        request_count=total_request_count,
        attempts=tuple(attempts),
        abort_reason=abort_reason,
        skipped_complete_count=sum(report.skipped_complete_count for report in reports),
    )


def _run_normal_google_refresh(
    settings: Settings,
    *,
    auth_service: GoogleAuthService,
    start: date | str,
    end: date | str,
    streams: list[str] | None,
    query_mode: str | None,
    data_source_family: str | None,
    timing_phases: dict[str, Any] | None = None,
) -> GoogleSyncReport:
    """Run normal Google refresh, daily-partitioning only list-mode HR."""

    if timing_phases is not None:
        timing_phases.setdefault("non_heart_rate", None)
        timing_phases.setdefault("heart_rate_by_civil_day", [])
    selected = parse_google_streams(streams)
    mode = parse_query_mode(query_mode)
    heart_rate_selected = any(item.stream is GoogleStream.HEART_RATE for item in selected)
    if mode is not GoogleQueryMode.LIST or not heart_rate_selected:
        non_heart_rate_started_ns = (
            monotonic_ns()
            if timing_phases is not None and not heart_rate_selected
            else None
        )
        report = run_google_refresh(
            settings,
            start=start,
            end=end,
            auth_service=auth_service,
            streams=streams,
            query_mode=query_mode,
            data_source_family=data_source_family,
        )
        if timing_phases is not None and non_heart_rate_started_ns is not None:
            timing_phases["non_heart_rate"] = {
                "duration_ms": _elapsed_milliseconds(non_heart_rate_started_ns),
                **_google_timing_counts(report),
            }
        return report

    window_start, window_end = validate_inclusive_window(start, end)
    family = parse_data_source_family(data_source_family)
    auth_context = _SyncAuthContext()
    non_heart_rate_streams = [
        item.code for item in selected if item.stream is not GoogleStream.HEART_RATE
    ]
    non_heart_rate_report = None
    if non_heart_rate_streams:
        non_heart_rate_started_ns = (
            monotonic_ns() if timing_phases is not None else None
        )
        non_heart_rate_report = run_google_refresh(
            settings,
            start=window_start,
            end=window_end,
            auth_service=auth_service,
            streams=non_heart_rate_streams,
            query_mode=query_mode,
            data_source_family=data_source_family,
            _auth_context=auth_context,
        )
        if timing_phases is not None and non_heart_rate_started_ns is not None:
            timing_phases["non_heart_rate"] = {
                "duration_ms": _elapsed_milliseconds(non_heart_rate_started_ns),
                **_google_timing_counts(non_heart_rate_report),
            }

    daily_reports: list[GoogleSyncReport] = []
    daily_attempts: list[GoogleSyncAttempt] = []
    abort_reason = non_heart_rate_report.abort_reason if non_heart_rate_report else None
    stop_days = (
        non_heart_rate_report is not None
        and non_heart_rate_report.abort_reason is not None
    )
    current_day = window_end
    while current_day >= window_start:
        if stop_days:
            daily_attempts.append(
                _not_run_heart_rate_day(
                    current_day,
                    query_mode=mode,
                    data_source_family=family,
                    reason=abort_reason or "previous_day_incomplete",
                )
            )
            current_day -= timedelta(days=1)
            continue

        heart_rate_day_metrics: dict[str, int | None] | None = (
            {} if timing_phases is not None else None
        )
        heart_rate_day_started_ns = (
            monotonic_ns() if timing_phases is not None else None
        )
        report = _run_heart_rate_day(
            settings,
            auth_service=auth_service,
            day=current_day,
            query_mode=query_mode,
            data_source_family=data_source_family,
            phase_metrics=heart_rate_day_metrics,
            _auth_context=auth_context,
        )
        if (
            timing_phases is not None
            and heart_rate_day_metrics is not None
            and heart_rate_day_started_ns is not None
        ):
            timing_phases["heart_rate_by_civil_day"].append(
                {
                    "civil_day": current_day.isoformat(),
                    "duration_ms": _elapsed_milliseconds(heart_rate_day_started_ns),
                    **heart_rate_day_metrics,
                }
            )
        daily_reports.append(report)
        if report.attempts:
            daily_attempts.extend(report.attempts)
        else:
            daily_attempts.append(
                _not_run_heart_rate_day(
                    current_day,
                    query_mode=mode,
                    data_source_family=family,
                    reason=report.abort_reason or report.status.value,
                )
            )
        if report.status not in {GoogleSyncStatus.SUCCEEDED, GoogleSyncStatus.EMPTY}:
            abort_reason = report.abort_reason
            if report.status is GoogleSyncStatus.REAUTH_REQUIRED:
                abort_reason = "reauth_required"
            stop_days = True
        current_day -= timedelta(days=1)

    attempts: list[GoogleSyncAttempt] = []
    non_heart_rate_attempts = {
        item.stream: item
        for item in (non_heart_rate_report.attempts if non_heart_rate_report else ())
    }
    for surface in selected:
        if surface.stream is GoogleStream.HEART_RATE:
            attempts.extend(daily_attempts)
        elif surface.code in non_heart_rate_attempts:
            attempts.append(non_heart_rate_attempts[surface.code])

    reports = ([non_heart_rate_report] if non_heart_rate_report else []) + daily_reports
    last_report = reports[-1] if reports else None
    return GoogleSyncReport(
        auth=last_report.auth if last_report else None,
        status=_roll_up_status(attempts, abort_reason),
        kind=GoogleRunKind.REFRESH,
        window_start=window_start.isoformat(),
        window_end_exclusive=inclusive_to_exclusive_end(window_end).isoformat(),
        request_count=sum(report.request_count for report in reports),
        query_mode=mode.value,
        data_source_family=family,
        streams=tuple(item.code for item in selected),
        sync_run_id=last_report.sync_run_id if last_report else None,
        attempts=tuple(attempts),
        abort_reason=abort_reason,
        skipped_complete_count=sum(report.skipped_complete_count for report in reports),
        auth_recovery=auth_context.diagnostics(),
    )


def _not_run_heart_rate_day(
    day: date,
    *,
    query_mode: GoogleQueryMode,
    data_source_family: str | None,
    reason: str,
) -> GoogleSyncAttempt:
    """Describe one untouched older HR day without inventing coverage."""

    return GoogleSyncAttempt(
        stream=GoogleStream.HEART_RATE.value,
        data_type="heart-rate",
        query_mode=query_mode.value,
        data_source_family=data_source_family,
        window_start=day.isoformat(),
        window_end_exclusive=(day + timedelta(days=1)).isoformat(),
        status=GoogleSyncStatus.NOT_RUN,
        coverage_status=None,
        not_run_reason=reason,
    )


def _run_heart_rate_day(
    settings: Settings,
    *,
    auth_service: GoogleAuthService,
    day: date,
    query_mode: str | None,
    data_source_family: str | None,
    phase_metrics: dict[str, int | None] | None = None,
    _auth_context: _SyncAuthContext | None = None,
) -> GoogleSyncReport:
    """Run one independently staged HR day with bounded continuation."""

    phase_timing = GoogleHrPhaseTiming() if phase_metrics is not None else None
    with _owner_heart_rate_day_refresh(
        settings,
        day=day,
        auth_service=auth_service,
        query_mode=query_mode,
        data_source_family=data_source_family,
        phase_timing=phase_timing,
        _auth_context=_auth_context,
    ) as refresh:
        reports = [refresh()]
        for _ in range(OWNER_REFRESH_GOOGLE_HEART_RATE_CONTINUATION_ROUNDS):
            if _resumable_heart_rate_attempt(reports[-1]) is None:
                break
            reports.append(refresh())
    if phase_metrics is not None:
        phase_metrics.update(_aggregate_google_timing_counts(reports))
        if phase_timing is not None:
            phase_metrics.update(phase_timing.as_dict())
    return _consolidate_google_refresh_reports(reports)


def run_owner_refresh(
    settings: Settings,
    *,
    as_of: str | None = None,
    trailing_window_days: int | None = None,
    is_cn: bool = False,
    streams: list[str] | None = None,
    query_mode: str | None = None,
    data_source_family: str | None = None,
    include_google_steps: bool = False,
    google_steps_catchup: bool = False,
) -> OwnerRefreshReport:
    """Run Garmin plus both Google refresh layers over one local-date window.

    Under the same established-runtime overlap lock this runs:

    1. existing bounded Garmin incremental sync;
    2. accepted bounded Garmin Training sync using the same Garmin client and
       exact validated date window;
    3. existing normal bounded Google refresh (CLI stream/query/family overrides
       apply only to this layer);
    4. fixed sleep-only Google refresh with ``query_mode=reconcile`` and
       ``data_source_family=google-wearables`` for the R05 exploratory cohort.

    Garmin remains the owner of incremental-window validation. Training and both
    Google layers receive the exact inclusive date window derived from that same
    validated Garmin window and retain their own refresh/checkpoint semantics.
    The optional Personal Fitness Age cache uses today's Moscow date only.
    """

    if google_steps_catchup and (not include_google_steps or as_of is not None):
        raise ValueError("Steps catch-up requires include Steps and the current Moscow date")
    owner_refresh_started_ns = monotonic_ns()
    paths = require_established_runtime(settings)
    as_of_date = validate_sync_date(as_of, settings=settings)
    window_days = validate_trailing_window_days(trailing_window_days)
    steps_as_of = None
    steps_plan = None
    if include_google_steps:
        steps_as_of = (
            as_of_date if as_of is not None
            else datetime.now(ZoneInfo(OWNER_REFRESH_STEPS_SELECTION_ZONE)).date()
        )
        if steps_as_of == date.min:
            raise ValueError("Steps previous civil date must be representable")
        steps_plan = StepsPlan(steps_as_of - timedelta(days=1))
    temperature = None
    # The installed catch-up wrapper passes the full set explicitly, with HR optional.
    routine_streams = {surface.code for surface in PRODUCTION_SYNC_SURFACES}
    default_google = not query_mode and not data_source_family and (
        not streams or (
            google_steps_catchup
            and set(streams) | {"heart_rate"} == routine_streams
        )
    )
    google_steps = None
    steps_progress = None
    window_start, window_end = compute_sync_window(as_of_date, window_days)

    with OwnerRefreshLock(paths), ExitStack() as resources:
        collection_policy = resolve_collection_policy(collection_policy_path(paths))
        if collection_policy.status is CollectionPolicyStatus.INVALID:
            raise OwnerRefreshPolicyError("collection_policy_invalid")
        if collection_policy.status is CollectionPolicyStatus.UNREADABLE:
            raise OwnerRefreshPolicyError("collection_policy_unreadable")
        disabled_google_streams = {
            scope_key.split(":", 1)[1]
            for scope_key in (
                collection_policy.snapshot.disabled_streams
                if collection_policy.snapshot is not None
                else ()
            )
            if scope_key.startswith("google:")
        }
        if include_google_steps and "steps" in disabled_google_streams:
            raise OwnerRefreshPolicyError("collection_policy_conflict")
        # Steps is an independent opt-in, never a normal Google sync surface.
        disabled_google_streams.intersection_update(
            surface.code for surface in PRODUCTION_SYNC_SURFACES
        )
        if disabled_google_streams:
            if not streams:
                # VALID OFF: the routine profile defaults exclude disabled streams.
                streams = [
                    surface.code
                    for surface in PRODUCTION_SYNC_SURFACES
                    if surface.code not in disabled_google_streams
                ]
            elif any(
                item.stream.value in disabled_google_streams
                for item in parse_google_streams(streams)
            ):
                raise OwnerRefreshPolicyError("collection_policy_conflict")

        preflight_timing: dict[str, int] = {}
        preflight_started_ns = monotonic_ns()
        cpu_started_ns = process_time_ns()
        try:
            resources.enter_context(ingestion_database(paths, preflight_timing=preflight_timing))
        except (OSError, ValueError, SQLAlchemyError, CommandError, RuntimeError) as exc:
            raise OwnerRefreshRuntimeError("database_preparation_failed") from exc
        preflight_timing["process_cpu_ms"] = max(0, process_time_ns() - cpu_started_ns) // 1_000_000
        preflight_timing["duration_ms"] = _elapsed_milliseconds(preflight_started_ns)

        if google_steps_catchup:
            try:
                # Persist activation before ANY Garmin/Google auth/provider work.
                steps_progress = activate_steps_refresh(settings, as_of=steps_as_of)
            except (OSError, SQLAlchemyError, ValueError) as exc:
                raise OwnerRefreshRuntimeError("steps_catchup_state_invalid") from exc

        garmin_started_ns = monotonic_ns()
        auth_started_ns = perf_counter_ns()
        garmin_auth = GarminAuthService(settings, is_cn=is_cn)
        garmin_client, garmin_auth_result = garmin_auth.load_existing()
        garmin_timing = GarminPhaseTiming(
            authorization_ns=max(0, perf_counter_ns() - auth_started_ns)
        )
        garmin = GarminIncrementalSync(
            settings,
            client=garmin_client,
            auth_result=garmin_auth_result,
            phase_timing=garmin_timing,
        ).run(as_of=as_of_date, trailing_window_days=window_days)
        garmin_duration_ms = _elapsed_milliseconds(garmin_started_ns)

        garmin_training_started_ns = monotonic_ns()
        garmin_training = _safe_garmin_training_report(
            GarminTrainingSync(
                settings,
                client=garmin_client,
                auth_result=garmin_auth_result,
            ).run(start=window_start, end=window_end)
        )
        garmin_training_duration_ms = _elapsed_milliseconds(garmin_training_started_ns)

        google_normal_started_ns = monotonic_ns()
        google_auth = GoogleAuthService(settings)
        google_normal_timing: dict[str, Any] = {
            "non_heart_rate": None,
            "heart_rate_by_civil_day": [],
        }
        google = _run_normal_google_refresh(
            settings,
            start=window_start,
            end=window_end,
            auth_service=google_auth,
            streams=streams,
            query_mode=query_mode,
            data_source_family=data_source_family,
            timing_phases=google_normal_timing,
        )
        google_normal_duration_ms = _elapsed_milliseconds(google_normal_started_ns)

        google_wearables_sleep_started_ns = monotonic_ns()
        google_wearables_sleep = run_google_refresh(
            settings,
            start=window_start,
            end=window_end,
            auth_service=google_auth,
            streams=list(OWNER_REFRESH_GOOGLE_WEARABLES_SLEEP_STREAMS),
            query_mode=OWNER_REFRESH_GOOGLE_WEARABLES_SLEEP_QUERY_MODE,
            data_source_family=OWNER_REFRESH_GOOGLE_WEARABLES_SLEEP_FAMILY,
        )
        google_wearables_sleep_duration_ms = _elapsed_milliseconds(
            google_wearables_sleep_started_ns
        )
        refresh_status = _combined_status(
            garmin.status,
            garmin_training["status"],
            google.status,
            google_wearables_sleep.status,
        )
        if steps_plan is not None:
            steps_started_ns = monotonic_ns()
            steps_timing = GoogleStepsPhaseTiming()
            if steps_progress is not None:
                google_steps = _run_steps_catchup(
                    settings, steps_progress, as_of=steps_as_of, phase_timing=steps_timing,
                )
                steps_status = google_steps["status"]
                steps_request_count = google_steps["request_count"]
            else:
                steps_report = acquire_steps(
                    settings, steps_plan,
                    auth_service=GoogleAuthService(settings, include_steps=True),
                    phase_timing=steps_timing,
                )
                steps_status = _steps_operational_status(steps_report)
                steps_request_count = steps_report["request_count"]
                google_steps = {
                    "as_of": steps_as_of.isoformat(),
                    "requested_date": steps_plan.day.isoformat(),
                    "selection_zone": OWNER_REFRESH_STEPS_SELECTION_ZONE,
                    "status": steps_status,
                    "acquisition": steps_report,
                }
            steps_duration_ms = _elapsed_milliseconds(steps_started_ns)
            refresh_status = _combined_status(
                garmin.status, garmin_training["status"], google.status,
                google_wearables_sleep.status, steps_status,
            )
        freshness_started_ns = monotonic_ns()
        try:
            freshness = read_consumer_freshness_projection_from_database(
                paths.database,
                evaluated_at_utc=datetime.now(UTC),
                evaluation_local_date=as_of_date,
                weight_cadence_days=settings.weight_cadence_days,
                collection_policy=collection_policy,
            )
        except Exception:
            # Freshness is a post-refresh diagnostic. Preserve the completed
            # provider result and expose only a stable consumer-level failure.
            freshness = _freshness_evaluation_failed_projection()
        freshness_duration_ms = _elapsed_milliseconds(freshness_started_ns)
        fitness_age = refresh_fitness_age(
            paths, explicit_date=as_of_date if as_of is not None else None
        )

        # Optional independent refresh last. Never borrow another stream's budget or cursor.
        if (
            default_google and google.status is GoogleSyncStatus.SUCCEEDED
            and google_wearables_sleep.status is GoogleSyncStatus.SUCCEEDED
            and (google_steps is None or google_steps["status"] != "reauth_required")
        ):
            try:
                result = run_google_refresh(
                    settings, start=window_start, end=window_end, auth_service=google_auth,
                    streams=[TEMPERATURE_STREAM],
                )
                temperature = (result.attempts[0] if result.attempts else result).status.value
            except (OSError, ValueError, SQLAlchemyError, RuntimeError):
                temperature = "failed"

    return OwnerRefreshReport(
        google_temperature=temperature,
        status=refresh_status,
        as_of=as_of_date.isoformat(),
        window_start=window_start.isoformat(),
        window_end=window_end.isoformat(),
        trailing_window_days=window_days,
        garmin=garmin,
        garmin_training=garmin_training,
        google=google,
        google_wearables_sleep=google_wearables_sleep,
        freshness=freshness,
        google_steps=google_steps,
        garmin_fitness_age=fitness_age,
        timing={
            "clock": "monotonic",
            "unit": "milliseconds",
            "phases": {
                "sqlite_preflight": preflight_timing,
                "garmin_normal": garmin_timing.as_dict(garmin_duration_ms),
                "garmin_training": {"duration_ms": garmin_training_duration_ms},
                "google_normal": {
                    "duration_ms": google_normal_duration_ms,
                    **google_normal_timing,
                },
                "google_wearables_sleep": {
                    "duration_ms": google_wearables_sleep_duration_ms,
                    **_google_timing_counts(google_wearables_sleep),
                },
                **({"google_steps": {
                    "duration_ms": steps_duration_ms,
                    "request_count": steps_request_count,
                    **steps_timing.as_dict(),
                }} if google_steps is not None else {}),
                "freshness_evaluation": {"duration_ms": freshness_duration_ms},
                "owner_refresh_total": {
                    "duration_ms": _elapsed_milliseconds(owner_refresh_started_ns)
                },
            },
        },
    )


__all__ = [
    "OWNER_REFRESH_CONTRACT_VERSION",
    "OWNER_REFRESH_GOOGLE_HEART_RATE_CONTINUATION_ROUNDS",
    "OWNER_REFRESH_GOOGLE_WEARABLES_SLEEP_FAMILY",
    "OWNER_REFRESH_GOOGLE_WEARABLES_SLEEP_QUERY_MODE",
    "OWNER_REFRESH_GOOGLE_WEARABLES_SLEEP_STREAMS",
    "OwnerRefreshBusyError",
    "OwnerRefreshLock",
    "OwnerRefreshPolicyError",
    "OwnerRefreshReport",
    "OwnerRefreshRuntimeError",
    "OwnerRefreshStatus",
    "require_established_runtime",
    "run_owner_refresh",
]
