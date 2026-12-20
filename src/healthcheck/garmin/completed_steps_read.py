"""Read-only Moscow completed-day selection over bounded saved acquisitions.

Success is a conjunction, not a run-status or parse-status shortcut: the supported
incremental/historical path calls the daily-summary provider method successfully
before persisting its original response (sync._fetch/_sync_surface/_persist_payload).
Exact observation/source/provider/event/batch links and verified original JSON
pin that path. A terminal partial run additionally needs the new immutable
daily-summary receipt; historic partials remain unproven. Succeeded legacy runs
retain their accepted proof. Mutable coverage/checkpoints and v1 stay untouched.
"""

from __future__ import annotations

import hashlib
from collections import defaultdict, namedtuple
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, time, timedelta
from time import monotonic
from zoneinfo import ZoneInfo

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from healthcheck.db.models import (
    GarminDailySummaryAcquisitionReceipt,
    GarminPayloadObservation,
    GarminRawPayload,
    GarminSource,
    IngestBatch,
    IngestEvent,
    Provider,
    RawArtifact,
    SyncRun,
)
from healthcheck.db.repositories import restore_stored_utc
from healthcheck.garmin.daily_summary_acquisition import acquisition_spine_reason, receipt_reason
from healthcheck.garmin.observed_steps import _calendar_date, _decode, _metric
from healthcheck.garmin.observed_steps_read import MAX_WINDOW_DAYS, StepsSourceIdentity
from healthcheck.garmin.steps_statistics import StepsStatistics, summarize_completed_days
from healthcheck.garmin.storage import ContentAddressedGarminPayloadStore
from healthcheck.web.read_snapshot import ensure_read_snapshot

READ_CONTRACT_VERSION = "garmin-completed-day-steps-moscow-v2"
# Fixed versioned completion policy (also exported), independent of the owner clock.
DISPLAY_ZONE = "Europe/Moscow"
MAX_CANDIDATES = 4096
MAX_PROVENANCE = 4096
MAX_ARTIFACTS = 1000
MAX_ARTIFACT_BYTES = 1024 * 1024
MAX_TOTAL_BYTES = 16 * 1024 * 1024
MAX_READ_SECONDS = 5.0
ALL_TIME_CONTRACT_VERSION = "garmin-completed-day-steps-moscow-all-time-v1"
ALL_TIME_BUDGET_VERSION = "garmin-completed-steps-all-time-budget-v1"
MAX_ALL_TIME_ARTIFACTS = 4096


# Immutable attribute-compatible tuples for the evidence validator, without ORM
# hydration of nine joined entities per observation. No saved-data cache.
_EVIDENCE_MODELS = (
    GarminPayloadObservation, GarminSource, GarminRawPayload, RawArtifact,
    SyncRun, Provider, IngestEvent, IngestBatch, GarminDailySummaryAcquisitionReceipt,
)
_EVIDENCE_FIELDS = (
    ("id", "garmin_source_id", "garmin_raw_payload_id", "raw_artifact_id", "sync_run_id",
     "ingest_event_id", "received_at", "observation_key", "stream_code", "payload_format",
     "source_contract_version", "normalization_contract_version", "fixture_id", "parse_status",
     "record_count", "diagnostics_json", "unknown_fields_json", "source_window_start_utc",
     "source_window_end_utc", "source_filename"),
    ("id", "provider_id", "acquisition_source_id", "provider_code", "source_kind",
     "source_instance_id"),
    ("id", "garmin_source_id", "raw_artifact_id", "content_hash", "stream_code", "payload_format"),
    ("id", "byte_size", "content_hash", "relative_storage_path"),
    ("id", "stream_code", "status", "completed_at", "provider_id", "acquisition_source_id",
     "requested_start", "requested_end"),
    ("id", "code"),
    ("id", "acquisition_source_id", "raw_artifact_id", "provider_stream", "semantic_fingerprint",
     "ingest_batch_id", "status"),
    ("id", "acquisition_source_id", "batch_kind", "parser_name", "parser_version", "status"),
    ("observation_id", "contract_version", "surface", "method", "requested_date",
     "original_calendar_date"),
)
_EVIDENCE_TUPLES = tuple(namedtuple(model.__name__, fields)
                         for model, fields in zip(_EVIDENCE_MODELS, _EVIDENCE_FIELDS, strict=True))
_EVIDENCE_COLUMNS = tuple(getattr(model, field)
                          for model, fields in zip(_EVIDENCE_MODELS, _EVIDENCE_FIELDS, strict=True)
                          for field in fields)


def _evidence_rows(session, query):
    rows = []
    for row in session.execute(query):
        parts, offset = [], 0
        for shape in _EVIDENCE_TUPLES:
            size = len(shape._fields)
            values = row[offset:offset + size]
            parts.append(shape(*values) if values[0] is not None else None)
            offset += size
        rows.append(tuple(parts))
    return rows


def completion_boundary(day: date) -> datetime:
    return datetime.combine(day + timedelta(days=1), time(), ZoneInfo(DISPLAY_ZONE)).astimezone(UTC)


@dataclass(frozen=True)
class CompletedStepsEvidence:
    observation_id: str
    raw_payload_id: str
    raw_artifact_id: str | None
    content_hash: str | None
    sync_run_id: str | None
    ingest_event_id: str | None
    received_at: datetime
    state: str
    value: int | None
    reason: str | None
    acquisition_proven: bool
    acquisition_proof: str | None = None
    acquisition_receipt_version: str | None = None


@dataclass(frozen=True)
class CompletedStepsDay:
    source_id: str
    calendar_date: date
    completion_boundary_utc: datetime
    state: str
    value: int | None = None
    reason: str | None = None
    latest_received_at: datetime | None = None
    evidence: tuple[CompletedStepsEvidence, ...] = ()
    search_complete: bool = True
    coverage: str = "unknown"
    device: str = "unknown"
    timezone: str = "unknown"
    finality: str = "unknown"


@dataclass(frozen=True)
class CompletedStepsWindow:
    source_id: str | None
    start_date: date
    end_date: date
    evaluated_at: datetime
    source_identity: StepsSourceIdentity | None
    source_choices: tuple[StepsSourceIdentity, ...]
    cells: tuple[CompletedStepsDay, ...]
    search_complete: bool
    candidates_examined: int
    provenance_examined: int
    artifacts_examined: int
    bytes_examined: int
    reason: str | None = None
    contract_version: str = READ_CONTRACT_VERSION
    display_zone: str = DISPLAY_ZONE


@dataclass(frozen=True)
class CompletedStepsHistory(CompletedStepsWindow):
    start_date: date | None
    contract_version: str = ALL_TIME_CONTRACT_VERSION
    budget_version: str = ALL_TIME_BUDGET_VERSION
    requested_end_date: date | None = None
    statistics: StepsStatistics | None = None

    @property
    def limits(self) -> dict:
        return {
            "metadata_candidates": MAX_CANDIDATES, "provenance": MAX_PROVENANCE,
            "unique_originals": MAX_ALL_TIME_ARTIFACTS,
            "bytes_per_original": MAX_ARTIFACT_BYTES, "total_bytes": MAX_TOTAL_BYTES,
            "cooperative_seconds": MAX_READ_SECONDS,
        }


def acquisition_reason(
    observation,
    source,
    raw,
    artifact,
    run,
    provider,
    event,
    batch,
    receipt=None,
    original_day=None,
):
    """Legacy success or an exact receipt; neither can hide a contradiction."""
    reason = acquisition_spine_reason(
        observation, source, raw, artifact, run, provider, event, batch
    )
    if reason:
        return reason
    if run.status not in {"succeeded", "partial"} or run.completed_at is None:
        return "acquisition_success_unproven"
    if receipt is not None:
        return receipt_reason(receipt, observation, run, original_day)
    return None if run.status == "succeeded" else "acquisition_success_unproven"


def read_completed_steps_window(
    session: Session,
    *,
    payload_store: ContentAddressedGarminPayloadStore,
    source_id: str | None,
    start_date: date,
    end_date: date,
    evaluated_at: datetime,
) -> CompletedStepsWindow:
    """Unchanged v2 window policy and 1000-original bound."""
    return _read_completed_steps(
        session, payload_store=payload_store, source_id=source_id,
        start_date=start_date, end_date=end_date, evaluated_at=evaluated_at,
    )


def read_completed_steps_windows(session: Session, *, payload_store, source_id,
                                 windows, evaluated_at, on_original=None):
    """Share the union metadata read, retaining each window's v2 limits/counters.

    The earlier window owns the broad query. An overflowing broad scan cannot
    prove a narrower prefix complete, so that case uses its original SQL query.
    The shared rows are discarded on return; originals remain independently
    verified under each window's existing byte/artifact budget.
    """
    windows = tuple(windows)
    if not 1 <= len(windows) <= 2:
        raise ValueError("one or two completed Steps windows required")
    shared, results = {}, {}
    for index in sorted(range(len(windows)), key=lambda i: windows[i][0]):
        start, end = windows[index]
        results[index] = _read_completed_steps(
            session, payload_store=payload_store, source_id=source_id,
            start_date=start, end_date=end, evaluated_at=evaluated_at, _shared=shared,
            _on_original=on_original,
        )
    return [results[i] for i in range(len(windows))]


def read_completed_steps_all_time(
    session: Session,
    *,
    payload_store: ContentAddressedGarminPayloadStore,
    source_id: str | None,
    evaluated_at: datetime,
    end_date: date | None = None,
    on_original=None,
) -> CompletedStepsHistory:
    """One exact source, one snapshot, one global versioned history budget.

    A separate entry point keeps window v2 and its limits intact. Statistics
    share the scan's elapsed budget; no yearly/window loop or prefix aggregate.
    """
    if not isinstance(evaluated_at, datetime) or evaluated_at.utcoffset() is None:
        raise ValueError("completed Steps requires an aware evaluation instant")
    if end_date is not None and type(end_date) is not date:
        raise ValueError("completed Steps requires a civil end date")
    started = monotonic()
    yesterday = evaluated_at.astimezone(ZoneInfo(DISPLAY_ZONE)).date() - timedelta(days=1)
    history = _read_completed_steps(
        session, payload_store=payload_store, source_id=source_id,
        start_date=None, end_date=min(end_date or yesterday, yesterday),
        evaluated_at=evaluated_at, _all_time=True, _started=started,
        _requested_end_date=end_date, _on_original=on_original,
    )
    if history.search_complete and history.start_date is not None:
        try:
            history = replace(history, statistics=summarize_completed_days(history))
        except ValueError:
            history = replace(history, cells=(), start_date=None, search_complete=False,
                              reason="daily_grain_unproven")
    if monotonic() - started > MAX_READ_SECONDS:
        return replace(history, cells=(), start_date=None, statistics=None,
                       search_complete=False, reason="time_limit_exceeded")
    return history


def _read_completed_steps(
    session: Session,
    *,
    payload_store: ContentAddressedGarminPayloadStore,
    source_id: str | None,
    start_date: date,
    end_date: date,
    evaluated_at: datetime,
    _all_time: bool = False,
    _started: float | None = None,
    _requested_end_date: date | None = None,
    _shared: dict | None = None,
    _on_original=None,
) -> CompletedStepsWindow:
    """Bound metadata, then scan relevant originals once in one snapshot.

    Requested civil bounds are retained. Current/future Moscow days are omitted.
    A fully validated immutable receipt can index an original outside the window.
    Otherwise unknown original day/integrity or any exhausted bound fails closed
    because its day/latest rank cannot be proved. Exact source selection
    is preserved; automatic choice requires one sole source in the verified range.
    """
    if type(end_date) is not date or (not _all_time and type(start_date) is not date):
        raise ValueError("completed Steps requires civil dates")
    if not _all_time and not 1 <= (end_date - start_date).days + 1 <= MAX_WINDOW_DAYS:
        raise ValueError("completed Steps window must contain 1 to 366 days")
    if source_id is not None and (not isinstance(source_id, str) or not source_id.strip()):
        raise ValueError("invalid exact source")
    if not isinstance(evaluated_at, datetime) or evaluated_at.utcoffset() is None:
        raise ValueError("completed Steps requires an aware evaluation instant")
    evaluated_at = evaluated_at.astimezone(UTC)
    today = evaluated_at.astimezone(ZoneInfo(DISPLAY_ZONE)).date()
    dates = () if _all_time else tuple(
        start_date + timedelta(days=i)
        for i in range((end_date - start_date).days + 1)
        if start_date + timedelta(days=i) < today
    )
    ensure_read_snapshot(session)
    started = monotonic() if _started is None else _started
    history_days = set()
    source = session.get(GarminSource, source_id) if source_id else None
    identity = None
    choices = ()
    candidates = provenance = artifacts = byte_count = 0

    def result(cells=(), reason=None, complete=True):
        result_type = CompletedStepsHistory if _all_time else CompletedStepsWindow
        return result_type(
            source_id,
            min(history_days) if _all_time and history_days and complete else start_date,
            end_date,
            evaluated_at,
            identity,
            choices,
            tuple(cells),
            complete,
            candidates,
            provenance,
            artifacts,
            byte_count,
            reason,
            **({"requested_end_date": _requested_end_date} if _all_time else {}),
        )

    def incomplete(reason):
        if _all_time:
            return result(reason=reason, complete=False)
        return result(
            (
                CompletedStepsDay(
                    source_id or "",
                    day,
                    completion_boundary(day),
                    "search_incomplete",
                    reason=reason,
                    search_complete=False,
                )
                for day in dates
            ),
            reason,
            False,
        )

    date_set = set(dates)

    def in_scope(day):
        return day <= end_date if _all_time else day in date_set

    def checked_acquisition(observation, src, raw, artifact, run, provider, event, batch,
                            receipt, day):
        if _shared is None:
            return acquisition_reason(observation, src, raw, artifact, run,
                                      provider, event, batch, receipt, day)
        reasons = _shared.setdefault("acquisition_reasons", {})
        key = (observation.id, day)
        if key not in reasons:
            reasons[key] = acquisition_reason(observation, src, raw, artifact, run,
                                              provider, event, batch, receipt, day)
        return reasons[key]

    if _all_time and source_id is None:
        return result(reason="source_selection_required")
    if source_id and (source is None or source.provider_code != "garmin_connect"):
        return result(reason="source_not_found")
    if source:
        identity = StepsSourceIdentity(
            source.id, source.provider_code, source.source_kind, source.source_instance_id
        )
    if not dates and not _all_time:
        return result(reason="no_completed_days")
    obs = GarminPayloadObservation
    query = (
        select(*_EVIDENCE_COLUMNS)
        .outerjoin(GarminSource, GarminSource.id == obs.garmin_source_id)
        .outerjoin(GarminRawPayload, GarminRawPayload.id == obs.garmin_raw_payload_id)
        .outerjoin(RawArtifact, RawArtifact.id == GarminRawPayload.raw_artifact_id)
        .outerjoin(SyncRun, SyncRun.id == obs.sync_run_id)
        .outerjoin(Provider, Provider.id == GarminSource.provider_id)
        .outerjoin(IngestEvent, IngestEvent.id == obs.ingest_event_id)
        .outerjoin(IngestBatch, IngestBatch.id == IngestEvent.ingest_batch_id)
        .outerjoin(
            GarminDailySummaryAcquisitionReceipt,
            GarminDailySummaryAcquisitionReceipt.observation_id == obs.id,
        )
        .where(
            obs.stream_code == "daily_health",
            obs.payload_format == "json",
            obs.source_filename == "daily_summary.json",
            obs.received_at <= evaluated_at,
        )
        .order_by(obs.received_at, obs.id)
        .limit(MAX_PROVENANCE + 1)
    )
    if not _all_time:
        query = query.where(obs.received_at >= completion_boundary(dates[0]))
    if source_id:
        query = query.where(obs.garmin_source_id == source_id)
    unfiltered_evidence_exists = query.exists()
    # Saved-byte replay cannot contribute acquisition evidence or spend its bounds.
    query = query.where(or_(SyncRun.id.is_(None), SyncRun.stream_code != "garmin_reprocess"))
    try:
        if _shared is not None and "rows" in _shared and len(_shared["rows"]) <= MAX_PROVENANCE:
            lower = completion_boundary(dates[0])
            rows = [row for row in _shared["rows"]
                    if restore_stored_utc(row[0].received_at) >= lower]
        else:
            rows = _evidence_rows(session, query)
            if _shared is not None:
                _shared["rows"] = rows
    except (ValueError, TypeError, OverflowError):
        return incomplete("acquisition_receipt_unreadable")
    provenance = len(rows)
    if provenance > MAX_PROVENANCE:
        return incomplete("provenance_limit_exceeded")
    raw_ids = {row[0].garmin_raw_payload_id for row in rows}
    candidates = len(raw_ids)
    if candidates > MAX_CANDIDATES:
        return incomplete("candidate_limit_exceeded")
    # Receipts are a trusted-writer index, not a replacement for verifying any
    # selected original. Keep a raw group unless EVERY acquisition has a valid,
    # agreeing outside-window index. In particular, a good receipt cannot hide
    # a legacy/unproven competitor sharing the same bytes.
    indexed_days = defaultdict(set)
    retained_ids = set()
    for observation, src, raw, artifact, run, provider, event, batch, receipt in rows:
        if monotonic() - started > MAX_READ_SECONDS:
            return incomplete("time_limit_exceeded")
        if run is not None and run.stream_code == "garmin_reprocess":
            continue
        raw_id = observation.garmin_raw_payload_id
        if receipt is None or checked_acquisition(
            observation,
            src,
            raw,
            artifact,
            run,
            provider,
            event,
            batch,
            receipt,
            receipt.original_calendar_date,
        ):
            retained_ids.add(raw_id)
            continue
        day = receipt.original_calendar_date
        indexed_days[raw_id].add(day)
        if in_scope(day):
            retained_ids.add(raw_id)
    retained_ids.update(key for key, days in indexed_days.items() if len(days) != 1)
    if len(retained_ids) > (MAX_ALL_TIME_ARTIFACTS if _all_time else MAX_ARTIFACTS):
        return incomplete("artifact_limit_exceeded")
    decoded = {}
    by_source_day = defaultdict(list)
    identities = {}
    for observation, src, raw, artifact, run, provider, event, batch, receipt in rows:
        if monotonic() - started > MAX_READ_SECONDS:
            return incomplete("time_limit_exceeded")
        # Reprocess is positively known to be saved-byte replay, not acquisition.
        if run is not None and run.stream_code == "garmin_reprocess":
            continue
        if observation.garmin_raw_payload_id not in retained_ids:
            continue
        if raw is None or artifact is None:
            return incomplete("original_not_evidenced")
        if raw.id not in decoded:
            if artifact.byte_size > MAX_ARTIFACT_BYTES:
                return incomplete("artifact_byte_limit_exceeded")
            if byte_count + artifact.byte_size > MAX_TOTAL_BYTES:
                return incomplete("total_byte_limit_exceeded")
            try:
                content = payload_store.read(
                    artifact.relative_storage_path,
                    max_bytes=(min(MAX_ARTIFACT_BYTES, MAX_TOTAL_BYTES - byte_count)
                               if _all_time else MAX_ARTIFACT_BYTES),
                )
            except (OSError, ValueError):
                return incomplete("original_unreadable")
            artifacts += 1
            byte_count += len(content)
            if (
                len(content) != artifact.byte_size
                or hashlib.sha256(content).hexdigest() != raw.content_hash
                or artifact.content_hash != raw.content_hash
            ):
                return incomplete("original_integrity_mismatch")
            payload, reason = _decode(content)
            day = _calendar_date(payload) if payload is not None else None
            if day is None:
                return incomplete(reason or "original_calendar_date_unproven")
            decoded[raw.id] = (day, _metric(payload))
            # Optional request-local projection. This proves bytes only. Callers
            # must also check the final window, acquisition and latest rank.
            if _on_original is not None and in_scope(day):
                _on_original(raw.id, day, payload)
        day, metric = decoded[raw.id]
        received = restore_stored_utc(observation.received_at)
        if _all_time and in_scope(day):
            history_days.add(day)
        if not in_scope(day) or received < completion_boundary(day):
            continue
        reason = checked_acquisition(
            observation, src, raw, artifact, run, provider, event, batch, receipt, day
        )
        evidence = CompletedStepsEvidence(
            observation.id,
            raw.id,
            artifact.id,
            raw.content_hash,
            observation.sync_run_id,
            observation.ingest_event_id,
            received,
            metric.state.value,
            metric.value,
            reason or metric.reason,
            reason is None,
            ("daily_summary_receipt" if receipt is not None else "succeeded_run")
            if reason is None
            else None,
            receipt.contract_version if receipt is not None else None,
        )
        by_source_day[observation.garmin_source_id, day].append(evidence)
        if src is not None and src.provider_code == "garmin_connect":
            identities[src.id] = StepsSourceIdentity(
                src.id, src.provider_code, src.source_kind, src.source_instance_id
            )
    if monotonic() - started > MAX_READ_SECONDS:
        return incomplete("time_limit_exceeded")
    if _all_time:
        dates = tuple(sorted(history_days))
        if not dates:
            # Preserve the empty-history reason for replay-only sources without counting replays.
            had_observations = bool(rows) or session.scalar(select(unfiltered_evidence_exists))
            return result(
                reason="no_completed_days" if had_observations else "source_not_evidenced"
            )
    choices = tuple(identities[key] for key in sorted(identities))
    if source_id is None:
        if len(choices) != 1:
            return result(reason="source_selection_required" if choices else "source_not_evidenced")
        identity = choices[0]
        source_id = identity.source_id
    cells = []
    for day in dates:
        evidence = tuple(by_source_day.get((source_id, day), ()))
        latest = max((item.received_at for item in evidence), default=None)
        group = [item for item in evidence if item.received_at == latest]
        states = {(item.state, item.value) for item in group}
        if not group:
            state, value, reason = "unavailable", None, "no_post_boundary_acquisition"
        elif any(not item.acquisition_proven for item in group):
            state, value, reason = (
                ("ambiguous", None, "divergent_latest_acquisitions")
                if any(item.acquisition_proven for item in group)
                else ("unavailable", None, "latest_acquisition_unproven")
            )
        elif len(states) != 1:
            state, value, reason = "ambiguous", None, "divergent_latest_acquisitions"
        else:
            state, value = next(iter(states))
            reason = group[0].reason
        cells.append(
            CompletedStepsDay(
                source_id, day, completion_boundary(day), state, value, reason, latest, evidence
            )
        )
    return result(cells)
