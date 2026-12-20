"""Metric quality and evidence for each persisted Garmin or Google sleep session."""

from __future__ import annotations

import json
import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from healthcheck.analytics.sleep_pairing import (
    ACCOUNT_WEARABLES_SLEEP_OBSERVATIONS,
    SleepSourceEligibility,
    _garmin_source_eligibility,
    _google_account_eligibility,
    _google_source_eligibility,
)
from healthcheck.db.models import (
    GarminPayloadObservation,
    GarminRawPayload,
    GarminRecordMetric,
    GarminSleepRecord,
    GarminSleepStageInterval,
    GarminSource,
    GarminSourceRecord,
    GoogleNormalizationAttempt,
    GooglePayloadObservation,
    GoogleRawPayload,
    GoogleRecordMetric,
    GoogleRecordSourceEvidence,
    GoogleSleepFieldState,
    GoogleSleepInterval,
    GoogleSleepRecord,
    GoogleSource,
    GoogleSourceRecord,
)
from healthcheck.db.repositories import restore_stored_utc
from healthcheck.garmin.analytic_contract import stable_manifest_hash
from healthcheck.sleep_quality import (
    SUMMARY_BOUNDS_METRIC,
    duration_quality_reason,
    garmin_confirmed_session_bounds,
    garmin_duration_bound_check,
    garmin_duration_session_bounds,
    garmin_summary_boundary_evidence,
)

R05_SLEEP_METRIC_PROJECTION_CONTRACT_VERSION = "r05-02-sleep-metric-projection-v3"
R05_SLEEP_METRIC_PROJECTION_RULE_VERSION = "r05-02-sleep-metric-rules-v3"

SLEEP_CANONICAL_METRIC_CODES: tuple[str, ...] = (
    "sleep_duration_asleep_seconds",
    "sleep_time_in_bed_seconds",
    "sleep_start_at",
    "sleep_end_at",
    "sleep_stage_light_seconds",
    "sleep_stage_deep_seconds",
    "sleep_stage_rem_seconds",
    "sleep_awake_waso_seconds",
)

_CURRENT = "current"
_VALUE = "value"
_MISSING = "missing"
_NULL = "null"
_INVALID = "invalid"
_STAGES = "STAGES"
_CLASSIC = "CLASSIC"
_UTC_INSTANT = "UTC instant"
_GOOGLE_STAGE_SUCCESS = "SUCCEEDED"
_STAGE_TARGETS = frozenset({"LIGHT", "DEEP", "REM", "AWAKE"})


@dataclass(frozen=True, slots=True)
class SleepMetricEvidenceRef:
    """Metadata-only immutable evidence locator; raw bodies are never copied."""

    provider: str
    source_id: str | None
    source_instance_id: str | None
    source_class: str | None
    source_kind: str | None
    record_id: str | None
    idempotency_key: str | None
    raw_payload_id: str | None
    content_hash: str | None
    observation_id: str | None
    observation_key: str | None
    metric_row_ids: tuple[str, ...] = ()
    field_state_row_id: str | None = None
    interval_ids: tuple[str, ...] = ()
    interval_snapshots: tuple[Mapping[str, object], ...] = ()
    observation_candidates: tuple[str, ...] = ()
    field_paths: tuple[str, ...] = ()
    attribution: Mapping[str, object] = field(default_factory=dict)
    normalization_provenance: Mapping[str, object] = field(default_factory=dict)
    quality_inputs: Mapping[str, object] = field(default_factory=dict)
    exclusion_basis: str | None = None
    immutable: bool = False

    def as_dict(self) -> dict[str, Any]:
        return {
            "provider": self.provider,
            "source_id": self.source_id,
            "source_instance_id": self.source_instance_id,
            "source_class": self.source_class,
            "source_kind": self.source_kind,
            "record_id": self.record_id,
            "idempotency_key": self.idempotency_key,
            "raw_payload_id": self.raw_payload_id,
            "content_hash": self.content_hash,
            "observation_id": self.observation_id,
            "observation_key": self.observation_key,
            "metric_row_ids": list(self.metric_row_ids),
            "field_state_row_id": self.field_state_row_id,
            "interval_ids": list(self.interval_ids),
            "interval_snapshots": [dict(item) for item in self.interval_snapshots],
            "observation_candidates": list(self.observation_candidates),
            "field_paths": list(self.field_paths),
            "attribution": dict(self.attribution),
            "normalization_provenance": dict(self.normalization_provenance),
            "quality_inputs": dict(self.quality_inputs),
            "exclusion_basis": self.exclusion_basis,
            "immutable": self.immutable,
        }


@dataclass(frozen=True, slots=True)
class SleepMetricInputDTO:
    """One side of one metric cell, including eligibility separate from state."""

    provider: str
    record_id: str | None
    state: str
    value: int | float | str | None
    unit: str | None
    field_path: str | None
    reason: str | None
    eligible: bool
    is_zero: bool
    variant: str | None
    comparison_basis: str | None
    evidence: SleepMetricEvidenceRef
    exclusion_basis: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "provider": self.provider,
            "record_id": self.record_id,
            "state": self.state,
            "value": self.value,
            "unit": self.unit,
            "field_path": self.field_path,
            "reason": self.reason,
            "eligible": self.eligible,
            "is_zero": self.is_zero,
            "variant": self.variant,
            "comparison_basis": self.comparison_basis,
            "evidence": self.evidence.as_dict(),
            "exclusion_basis": self.exclusion_basis,
        }


@dataclass(frozen=True, slots=True)
class _StoredSleepSide:
    provider: str
    source: GarminSource | GoogleSource
    record: GarminSourceRecord | GoogleSourceRecord
    metrics: tuple[GarminRecordMetric | GoogleRecordMetric, ...]
    stages: tuple[GarminSleepStageInterval | GoogleSleepInterval, ...]
    field_state: GoogleSleepFieldState | None
    evidence: SleepMetricEvidenceRef


@dataclass(frozen=True, slots=True)
class _MetricOutcome:
    state: str
    value: int | float | str | None
    unit: str | None
    field_path: str | None
    reason: str | None
    eligible: bool
    variant: str | None
    comparison_basis: str | None
    evidence: SleepMetricEvidenceRef
    exclusion_basis: str | None = None


@dataclass(frozen=True, slots=True)
class _ValidatedIntervals:
    rows: tuple[GarminSleepStageInterval | GoogleSleepInterval, ...]
    reason: str | None


@dataclass(frozen=True, slots=True)
class _StageCollection:
    state: str
    metric_row: GarminRecordMetric | GoogleRecordMetric | None
    field_state: GoogleSleepFieldState | None
    validation: _ValidatedIntervals
    reason: str | None


def _metric_map(
    rows: Sequence[GarminRecordMetric | GoogleRecordMetric],
) -> dict[str, GarminRecordMetric | GoogleRecordMetric]:
    return {row.metric_code: row for row in rows}


def _metric_value(row: GarminRecordMetric | GoogleRecordMetric | None) -> object:
    if row is None:
        return None
    if row.value_number is not None:
        return row.value_number
    return row.value_text


def _finite_number(value: object) -> int | float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if not math.isfinite(float(value)):
        return None
    if isinstance(value, float) and value.is_integer():
        return int(value)
    return value


def _iso_utc(value: datetime | None) -> str | None:
    restored = restore_stored_utc(value)
    if restored is None:
        return None
    return restored.isoformat().replace("+00:00", "Z")


def _numeric_value(value: int | float) -> int | float:
    if isinstance(value, float) and value.is_integer():
        return int(value)
    return value


def _json_object(value: str | None) -> object:
    if value is None:
        return None
    try:
        return json.loads(value)
    except (TypeError, json.JSONDecodeError):
        return None


def _evidence_for(
    side: _StoredSleepSide,
    *,
    metric_rows: Sequence[GarminRecordMetric | GoogleRecordMetric] = (),
    interval_rows: Sequence[GarminSleepStageInterval | GoogleSleepInterval] = (),
    field_state: GoogleSleepFieldState | None = None,
    exclusion_basis: str | None = None,
) -> SleepMetricEvidenceRef:
    """Extend record provenance with the exact rows used by one metric."""

    field_paths = set(side.evidence.field_paths)
    field_paths.update(row.field_path for row in metric_rows if row.field_path)
    for row in interval_rows:
        for name in (
            "start_source_field",
            "end_source_field",
            "start_source_local_field",
            "end_source_local_field",
            "start_source_utc_field",
            "end_source_utc_field",
        ):
            value = getattr(row, name, None)
            if value:
                field_paths.add(value)
    return replace(
        side.evidence,
        metric_row_ids=tuple(sorted({row.id for row in metric_rows})),
        field_state_row_id=(
            field_state.sleep_record_id
            if field_state is not None
            else side.evidence.field_state_row_id
        ),
        interval_ids=tuple(row.id for row in interval_rows),
        interval_snapshots=tuple(_interval_snapshot(row) for row in interval_rows),
        field_paths=tuple(sorted(field_paths)),
        quality_inputs={
            "metric_rule_version": R05_SLEEP_METRIC_PROJECTION_RULE_VERSION,
            "record_start_precision": side.record.temporal_precision,
            "record_start_at_utc": _iso_utc(side.record.source_timestamp_utc),
            "stage_status_succeeded": _stage_status(side) == _GOOGLE_STAGE_SUCCESS
            if side.provider == "google" else None,
            "session_state": side.field_state.sleep_interval_state
            if side.field_state is not None else None,
            "stages_state": side.field_state.sleep_stages_state
            if side.field_state is not None else None,
            **({"summary_boundary": garmin_summary_boundary_evidence(side.record, side.metrics)}
               if side.provider == "garmin"
               and any(row.metric_code == SUMMARY_BOUNDS_METRIC for row in metric_rows) else {}),
            **({"session_bound_validation": garmin_duration_bound_check(
                side.record, side.stages, side.metrics,
                next((_finite_number(row.value_number) for row in metric_rows
                      if row.metric_code == "sleep_duration_seconds"), None))}
               if side.provider == "garmin"
               and any(row.metric_code == "sleep_duration_seconds" for row in metric_rows) else {}),
            "metrics": [
                {"id": row.id, "metric_code": row.metric_code, "state": row.state,
                 "value_number": _finite_number(row.value_number), "unit": row.unit,
                 "reason": row.reason}
                for row in sorted(metric_rows, key=lambda r: (r.metric_code, r.id))
            ],
        },
        exclusion_basis=exclusion_basis or side.evidence.exclusion_basis,
    )


def _interval_snapshot(
    row: GarminSleepStageInterval | GoogleSleepInterval,
) -> dict[str, object]:
    """Freeze typed interval semantics so #102 need not reread mutable rows."""

    snapshot: dict[str, object] = {
        "id": row.id,
        "ordinal": row.ordinal,
        "start_precision": row.start_precision,
        "end_precision": row.end_precision,
        "start_at_utc": _iso_utc(row.start_at_utc),
        "end_at_utc": _iso_utc(row.end_at_utc),
        "start_source_field": getattr(row, "start_source_field", None),
        "end_source_field": getattr(row, "end_source_field", None),
        "start_source_local_field": getattr(row, "start_source_local_field", None),
        "end_source_local_field": getattr(row, "end_source_local_field", None),
        "start_source_utc_field": getattr(row, "start_source_utc_field", None),
        "end_source_utc_field": getattr(row, "end_source_utc_field", None),
        "activity_level": getattr(row, "activity_level", None),
        "stage_type": getattr(row, "stage_type", None),
        "interval_kind": getattr(row, "interval_kind", "sleep_stage"),
        "interval_state": getattr(row, "interval_state", _VALUE),
        "start_state": getattr(row, "start_state", _VALUE),
        "end_state": getattr(row, "end_state", _VALUE),
    }
    for prefix in ("start", "end"):
        temporal = _json_object(getattr(row, f"{prefix}_temporal_json", None))
        if temporal is not None:
            snapshot[f"{prefix}_temporal"] = temporal
    if isinstance(row, GoogleSleepInterval):
        snapshot["create_time"] = row.create_time
        snapshot["update_time"] = row.update_time
    return snapshot


def _source_attribution(
    source: GarminSource | GoogleSource,
    record: GarminSourceRecord | GoogleSourceRecord,
    eligibility: SleepSourceEligibility,
) -> dict[str, object]:
    values: dict[str, object] = {
        "source_eligibility": eligibility.as_dict(),
        "provider_code": source.provider_code,
        "source_kind": source.source_kind,
        "source_instance_id": source.source_instance_id,
        "device_attributed": source.device_attributed,
        "device_code": source.device_code,
        "device_model": source.device_model,
        "record_projection_status": record.projection_status,
    }
    if isinstance(record, GoogleSourceRecord):
        values.update(
            {
                "query_mode": record.query_mode,
                "data_source_family": record.data_source_family,
            }
        )
    else:
        values.update(
            {
                "surface_code": record.surface_code,
                "collection_key": record.collection_key,
            }
        )
    return values


@dataclass(frozen=True)
class _SleepEvidenceInputs:
    """Preloaded metadata for the existing evidence rules; no raw bodies."""

    raw: GarminRawPayload | GoogleRawPayload | None
    observations: tuple[GarminPayloadObservation | GooglePayloadObservation, ...]
    attempts: tuple[GoogleNormalizationAttempt, ...] = ()
    source_evidence: GoogleRecordSourceEvidence | None = None


def _normalization_provenance(
    session: Session,
    *,
    provider: str,
    raw: GarminRawPayload | GoogleRawPayload | None,
    record: GarminSourceRecord | GoogleSourceRecord,
    observation: GarminPayloadObservation | GooglePayloadObservation | None,
    observation_candidates: Sequence[str],
    observation_valid: bool,
    inputs: _SleepEvidenceInputs | None = None,
) -> dict[str, object]:
    """Freeze normalization identity without copying provider payload bodies."""

    raw_values: dict[str, object] = {
        "id": raw.id if raw is not None else None,
        "raw_artifact_id": getattr(raw, "raw_artifact_id", None),
        "content_hash": getattr(raw, "content_hash", None),
        "source_contract_version": getattr(raw, "source_contract_version", None),
        "normalization_contract_version": getattr(
            raw, "normalization_contract_version", None
        ),
    }
    observation_values: dict[str, object] = {
        "id": observation.id if observation is not None else None,
        "observation_key": getattr(observation, "observation_key", None),
        "source_contract_version": getattr(
            observation, "source_contract_version", None
        ),
        "normalization_contract_version": getattr(
            observation, "normalization_contract_version", None
        ),
        "reconciliation_contract_version": getattr(
            observation, "reconciliation_contract_version", None
        ),
    }
    attempts: list[dict[str, object]] = []
    source_evidence: dict[str, object] = {
        "record_id": record.id,
        "state": None,
        "field_path": None,
        "evidence_hash": None,
    }
    if provider == "google" and observation is not None:
        attempts = [
            {
                "id": item.id,
                "attempt_key": item.attempt_key,
                "normalization_contract_version": item.normalization_contract_version,
                "projection_fingerprint": item.projection_fingerprint,
                "source_contract_version": item.source_contract_version,
                "stream_code": item.stream_code,
                "query_mode": item.query_mode,
                "data_source_family": item.data_source_family,
            }
            for item in (session.scalars(
                select(GoogleNormalizationAttempt)
                .where(GoogleNormalizationAttempt.observation_id == observation.id)
                .order_by(
                    GoogleNormalizationAttempt.normalization_contract_version,
                    GoogleNormalizationAttempt.attempted_at,
                    GoogleNormalizationAttempt.id,
                )
            ) if inputs is None else (
                item for item in inputs.attempts if item.observation_id == observation.id
            ))
        ]
        evidence_row = (session.get(GoogleRecordSourceEvidence, record.id)
                        if inputs is None else inputs.source_evidence)
        if evidence_row is not None:
            parsed_evidence = _json_object(evidence_row.evidence_json)
            source_evidence = {
                "record_id": evidence_row.record_id,
                "state": evidence_row.state,
                "field_path": evidence_row.field_path,
                "evidence_hash": (
                    stable_manifest_hash(parsed_evidence)
                    if isinstance(parsed_evidence, Mapping)
                    else None
                ),
            }
    status = "complete"
    if raw is None or not isinstance(raw_values["content_hash"], str):
        status = "unavailable"
    elif len(observation_candidates) != 1:
        status = "ambiguous"
    elif not observation_valid:
        status = "incomplete"
    elif provider == "google" and not attempts:
        status = "incomplete"
    fingerprint = stable_manifest_hash(
        {
            "provider": provider,
            "record_id": record.id,
            "raw": raw_values,
            "observation_candidates": list(observation_candidates),
            "observation": observation_values,
            "attempts": attempts,
            "source_evidence": source_evidence,
            "record_normalization_contract_version": getattr(
                record, "normalization_contract_version", None
            ),
            "record_reconciliation_contract_version": getattr(
                record, "reconciliation_contract_version", None
            ),
        }
    )
    return {
        "status": status,
        "normalization_contract_version": getattr(
            record, "normalization_contract_version", None
        ),
        "reconciliation_contract_version": getattr(
            record, "reconciliation_contract_version", None
        ),
        "normalization_attempt_id": attempts[0]["id"] if len(attempts) == 1 else None,
        "normalization_attempt_key": (
            attempts[0]["attempt_key"] if len(attempts) == 1 else None
        ),
        "projection_fingerprint": (
            attempts[0]["projection_fingerprint"] if len(attempts) == 1 else None
        ),
        "normalization_attempts": attempts,
        "raw_payload": raw_values,
        "observation": observation_values,
        "observation_candidates": list(observation_candidates),
        "source_record": {
            "id": record.id,
            "projection_status": getattr(record, "projection_status", None),
            "record_status": getattr(record, "record_status", None),
            "normalization_contract_version": getattr(
                record, "normalization_contract_version", None
            ),
            "reconciliation_contract_version": getattr(
                record, "reconciliation_contract_version", None
            ),
        },
        "source_evidence": source_evidence,
        "normalization_fingerprint": fingerprint,
    }


def _record_evidence(
    session: Session,
    *,
    provider: str,
    source: GarminSource | GoogleSource,
    record: GarminSourceRecord | GoogleSourceRecord,
    eligibility: SleepSourceEligibility,
    inputs: _SleepEvidenceInputs | None = None,
) -> SleepMetricEvidenceRef:
    """Resolve immutable payload metadata without reading the raw body."""

    raw_payload_id = record.raw_payload_id
    raw: GarminRawPayload | GoogleRawPayload | None = inputs.raw if inputs is not None else (
        session.get(GarminRawPayload, raw_payload_id)
        if provider == "garmin"
        else session.get(GoogleRawPayload, raw_payload_id)
    )
    content_hash = raw.content_hash if raw is not None else None
    observation_id: str | None = None
    observation_key: str | None = None
    observation_candidates: tuple[str, ...] = ()
    observation_valid = False
    observation: GarminPayloadObservation | GooglePayloadObservation | None = None

    if provider == "garmin":
        candidates = list(inputs.observations) if inputs is not None else list(
            session.scalars(
                select(GarminPayloadObservation)
                .where(GarminPayloadObservation.garmin_raw_payload_id == raw_payload_id)
                .order_by(GarminPayloadObservation.received_at, GarminPayloadObservation.id)
            )
        )
        if record.ingest_event_id is not None:
            matched = [
                item for item in candidates if item.ingest_event_id == record.ingest_event_id
            ]
            if matched:
                candidates = matched
        observation_candidates = tuple(item.id for item in candidates)
        if len(candidates) == 1:
            observation = candidates[0]
            observation_id = observation.id
            observation_key = observation.observation_key
            observation_valid = (
                observation.garmin_raw_payload_id == raw_payload_id
                and observation.garmin_source_id == record.garmin_source_id
            )
    else:
        assert isinstance(record, GoogleSourceRecord)
        if record.observation_id is not None:
            observation = (
                session.get(GooglePayloadObservation, record.observation_id) if inputs is None
                else next((item for item in inputs.observations
                           if item.id == record.observation_id), None)
            )
            if observation is not None:
                observation_candidates = (observation.id,)
                observation_id = observation.id
                observation_key = observation.observation_key
                observation_valid = (
                    observation.google_raw_payload_id == raw_payload_id
                    and observation.google_source_id == record.google_source_id
                )
        else:
            candidates = list(inputs.observations) if inputs is not None else list(
                session.scalars(
                    select(GooglePayloadObservation)
                    .where(GooglePayloadObservation.google_raw_payload_id == raw_payload_id)
                    .order_by(GooglePayloadObservation.received_at, GooglePayloadObservation.id)
                )
            )
            observation_candidates = tuple(item.id for item in candidates)
            if len(candidates) == 1:
                observation = candidates[0]
                observation_id = observation.id
                observation_key = observation.observation_key
                observation_valid = observation.google_source_id == record.google_source_id

    immutable = (
        raw is not None
        and isinstance(content_hash, str)
        and len(content_hash) >= 32
        and observation_valid
        and record.projection_status == _CURRENT
    )
    reason: str | None = None
    if raw is None:
        reason = "raw_payload_missing"
    elif not isinstance(content_hash, str) or len(content_hash) < 32:
        reason = "raw_payload_content_hash_missing"
    elif not observation_candidates:
        reason = "observation_provenance_missing"
    elif len(observation_candidates) != 1:
        reason = "observation_provenance_ambiguous"
    elif not observation_valid:
        reason = "observation_provenance_mismatch"
    elif record.projection_status != _CURRENT:
        reason = "record_projection_not_current"

    return SleepMetricEvidenceRef(
        provider=provider,
        source_id=source.id,
        source_instance_id=source.source_instance_id,
        source_class=eligibility.source_class,
        source_kind=source.source_kind,
        record_id=record.id,
        idempotency_key=record.idempotency_key,
        raw_payload_id=raw_payload_id,
        content_hash=content_hash,
        observation_id=observation_id,
        observation_key=observation_key,
        observation_candidates=observation_candidates,
        field_paths=tuple(
            item
            for item in (
                record.source_field,
                record.source_local_field,
                record.source_utc_field,
            )
            if item
        ),
        attribution=_source_attribution(source, record, eligibility),
        normalization_provenance=_normalization_provenance(
            session,
            provider=provider,
            raw=raw,
            record=record,
            observation=observation,
            observation_candidates=observation_candidates,
            observation_valid=observation_valid,
            inputs=inputs,
        ),
        exclusion_basis=reason,
        immutable=immutable,
    )


def _load_garmin_sleep_record_side(
    session: Session, record_id: str, *, cohort: str
) -> _StoredSleepSide | None:
    """Load one persisted side without requiring or manufacturing a pair."""
    record = session.get(GarminSourceRecord, record_id)
    if record is None:
        return None
    source = session.get(GarminSource, record.garmin_source_id)
    if source is None:
        return None
    metrics = tuple(
        session.scalars(
            select(GarminRecordMetric)
            .where(GarminRecordMetric.record_id == record.id)
            .order_by(GarminRecordMetric.metric_code, GarminRecordMetric.id)
        )
    )
    sleep_record = session.get(GarminSleepRecord, record.id)
    stages: tuple[GarminSleepStageInterval, ...] = ()
    if sleep_record is not None:
        stages = tuple(
            session.scalars(
                select(GarminSleepStageInterval)
                .where(GarminSleepStageInterval.sleep_record_id == sleep_record.record_id)
                .order_by(GarminSleepStageInterval.ordinal, GarminSleepStageInterval.id)
            )
        )
    eligibility = _garmin_source_eligibility(record, source, cohort=cohort)
    return _StoredSleepSide(
        provider="garmin",
        source=source,
        record=record,
        metrics=metrics,
        stages=stages,
        field_state=None,
        evidence=_record_evidence(
            session,
            provider="garmin",
            source=source,
            record=record,
            eligibility=eligibility,
        ),
    )


def _load_google_sleep_record_side(
    session: Session, record_id: str, *, cohort: str
) -> _StoredSleepSide | None:
    """Load one persisted side using the same R05 evidence/eligibility rules."""
    record = session.get(GoogleSourceRecord, record_id)
    if record is None:
        return None
    source = session.get(GoogleSource, record.google_source_id)
    if source is None:
        return None
    metrics = tuple(
        session.scalars(
            select(GoogleRecordMetric)
            .where(GoogleRecordMetric.record_id == record.id)
            .order_by(GoogleRecordMetric.metric_code, GoogleRecordMetric.id)
        )
    )
    typed = session.get(GoogleSleepRecord, record.id)
    field_state = session.get(GoogleSleepFieldState, record.id)
    intervals: tuple[GoogleSleepInterval, ...] = ()
    if typed is not None:
        intervals = tuple(
            session.scalars(
                select(GoogleSleepInterval)
                .where(GoogleSleepInterval.sleep_record_id == typed.record_id)
                .order_by(GoogleSleepInterval.interval_kind, GoogleSleepInterval.ordinal)
            )
        )
    evidence_row = session.get(GoogleRecordSourceEvidence, record.id)
    eligibility = _google_source_eligibility(record, source, evidence_row)
    if cohort == ACCOUNT_WEARABLES_SLEEP_OBSERVATIONS:
        eligibility = _google_account_eligibility(eligibility, source, evidence_row)
    return _StoredSleepSide(
        provider="google",
        source=source,
        record=record,
        metrics=metrics,
        stages=intervals,
        field_state=field_state,
        evidence=_record_evidence(
            session,
            provider="google",
            source=source,
            record=record,
            eligibility=eligibility,
        ),
    )


def _outcome_missing(
    *,
    provider: str,
    record_id: str | None,
    variant: str | None,
    reason: str,
    evidence: SleepMetricEvidenceRef | None = None,
    field_path: str | None = None,
    state: str = _MISSING,
    unit: str | None = None,
    exclusion_basis: str | None = None,
) -> _MetricOutcome:
    return _MetricOutcome(
        state=state,
        value=None,
        unit=unit,
        field_path=field_path,
        reason=reason,
        eligible=False,
        variant=variant,
        comparison_basis=None,
        evidence=evidence or _empty_evidence(provider, record_id),
        exclusion_basis=exclusion_basis,
    )


def _outcome_from_scalar(
    side: _StoredSleepSide | None,
    *,
    metric_code: str,
    expected_unit: str,
    variant: str | None,
    multiplier: int | float = 1,
    output_unit: str | None = None,
) -> _MetricOutcome:
    if side is None:
        return _outcome_missing(
            provider="unknown",
            record_id=None,
            variant=variant,
            reason="persisted_record_missing",
            unit=output_unit or expected_unit,
        )
    metrics = _metric_map(side.metrics)
    row = metrics.get(metric_code)
    normalized_unit = output_unit or expected_unit
    state, state_reason = _state_reason(row)
    evidence = _evidence_for(side, metric_rows=(row,) if row is not None else ())
    if state != _VALUE:
        return _MetricOutcome(
            state=state,
            value=None,
            unit=normalized_unit if row is None else row.unit,
            field_path=row.field_path if row is not None else None,
            reason=state_reason,
            eligible=False,
            variant=variant,
            comparison_basis=None,
            evidence=evidence,
        )
    assert row is not None
    raw_value = _finite_number(row.value_number)
    if raw_value is None:
        return _MetricOutcome(
            state=state,
            value=None,
            unit=row.unit,
            field_path=row.field_path,
            reason="metric_value_invalid",
            eligible=False,
            variant=variant,
            comparison_basis=None,
            evidence=_evidence_for(
                side, metric_rows=(row,), exclusion_basis="metric_value_invalid"
            ),
            exclusion_basis="metric_value_invalid",
        )
    if row.unit != expected_unit:
        reason = "metric_unit_mismatch"
        return _MetricOutcome(
            state=state,
            value=None,
            unit=row.unit,
            field_path=row.field_path,
            reason=reason,
            eligible=False,
            variant=variant,
            comparison_basis=None,
            evidence=_evidence_for(side, metric_rows=(row,), exclusion_basis=reason),
            exclusion_basis=reason,
        )
    value = _finite_number(raw_value * multiplier)
    if value is None:
        reason = "metric_value_invalid"
        return _MetricOutcome(
            state=_INVALID, value=None, unit=normalized_unit, field_path=row.field_path,
            reason=reason, eligible=False, variant=variant, comparison_basis=None,
            evidence=replace(evidence, exclusion_basis=reason), exclusion_basis=reason,
        )
    if metric_code in {"sleep_duration_seconds", "sleep_summary_minutes_asleep"}:
        # Freeze the dependencies used for quality decisions. Google TST uses
        # its summaries and explicit session; stage quality cannot supply a
        # missing session boundary or invalidate an independent valid summary.
        dependency_codes = (
            {metric_code, "sleep_summary_minutes_in_sleep_period"}
            if side.provider == "google" else {
                metric_code, "sleep_summary_minutes_in_sleep_period", "sleep_stages",
                "sleep_metadata_stages_status", SUMMARY_BOUNDS_METRIC,
            }
        )
        evidence = _evidence_for(
            side,
            metric_rows=tuple(m for m in side.metrics if m.metric_code in dependency_codes),
            interval_rows=_google_session_rows(side) if side.provider == "google" else side.stages,
            field_state=side.field_state,
        )
        reason = _duration_quality_reason(side, value, variant=variant)
        if reason is not None:
            return _MetricOutcome(
                state=_INVALID, value=value, unit=normalized_unit, field_path=row.field_path,
                reason=reason, eligible=False, variant=variant,
                comparison_basis="persisted_metric",
                evidence=replace(evidence, exclusion_basis=reason), exclusion_basis=reason,
            )
    if not side.evidence.immutable:
        reason = side.evidence.exclusion_basis or "immutable_input_evidence_unavailable"
        return _MetricOutcome(
            state=state,
            value=value,
            unit=normalized_unit,
            field_path=row.field_path,
            reason=reason,
            eligible=False,
            variant=variant,
            comparison_basis="persisted_metric",
            evidence=_evidence_for(side, metric_rows=(row,), exclusion_basis=reason),
            exclusion_basis=reason,
        )
    return _MetricOutcome(
        state=state,
        value=value,
        unit=normalized_unit,
        field_path=row.field_path,
        reason=None,
        eligible=True,
        variant=variant,
        comparison_basis="persisted_metric",
        evidence=evidence,
    )


def _outcome_from_text(
    side: _StoredSleepSide | None,
    *,
    metric_code: str,
    variant: str | None,
) -> _MetricOutcome:
    if side is None:
        return _outcome_missing(
            provider="unknown", record_id=None, variant=variant, reason="persisted_record_missing"
        )
    row = _metric_map(side.metrics).get(metric_code)
    state, state_reason = _state_reason(row)
    evidence = _evidence_for(side, metric_rows=(row,) if row is not None else ())
    if state != _VALUE:
        return _MetricOutcome(
            state=state,
            value=None,
            unit=row.unit if row is not None else None,
            field_path=row.field_path if row is not None else None,
            reason=state_reason,
            eligible=False,
            variant=variant,
            comparison_basis=None,
            evidence=evidence,
        )
    assert row is not None
    if not isinstance(row.value_text, str) or not row.value_text.strip():
        reason = "metric_value_invalid"
        return _MetricOutcome(
            state=state,
            value=None,
            unit=row.unit,
            field_path=row.field_path,
            reason=reason,
            eligible=False,
            variant=variant,
            comparison_basis=None,
            evidence=_evidence_for(side, metric_rows=(row,), exclusion_basis=reason),
            exclusion_basis=reason,
        )
    value = row.value_text.strip()
    if not side.evidence.immutable:
        reason = side.evidence.exclusion_basis or "immutable_input_evidence_unavailable"
        return _MetricOutcome(
            state=state,
            value=value,
            unit=row.unit,
            field_path=row.field_path,
            reason=reason,
            eligible=False,
            variant=variant,
            comparison_basis="persisted_metric",
            evidence=_evidence_for(side, metric_rows=(row,), exclusion_basis=reason),
            exclusion_basis=reason,
        )
    return _MetricOutcome(
        state=state,
        value=value,
        unit=row.unit,
        field_path=row.field_path,
        reason=None,
        eligible=True,
        variant=variant,
        comparison_basis="persisted_metric",
        evidence=evidence,
    )


def _google_sleep_variant(side: _StoredSleepSide | None) -> str | None:
    outcome = _outcome_from_text(side, metric_code="sleep_type", variant=None)
    if not outcome.eligible:
        return None
    if outcome.value not in {_CLASSIC, _STAGES}:
        return None
    return str(outcome.value)


def _stage_state_and_row(
    side: _StoredSleepSide | None,
) -> tuple[str, GarminRecordMetric | GoogleRecordMetric | None, str | None]:
    if side is None:
        return _MISSING, None, "persisted_record_missing"
    if side.provider == "garmin":
        row = _metric_map(side.metrics).get("sleep_stages")
        state, reason = _state_reason(row)
        return state, row, reason
    if side.field_state is None:
        return _MISSING, None, "sleep_stages_state_missing"
    return side.field_state.sleep_stages_state, None, None


def _stage_status(side: _StoredSleepSide | None) -> str | None:
    if side is None or side.provider != "google":
        return None
    row = _metric_map(side.metrics).get("sleep_metadata_stages_status")
    if row is None or row.state != _VALUE or not isinstance(row.value_text, str):
        return None
    return row.value_text.strip()


def _interval_start(row: GarminSleepStageInterval | GoogleSleepInterval) -> datetime | None:
    return restore_stored_utc(row.start_at_utc)


def _interval_end(row: GarminSleepStageInterval | GoogleSleepInterval) -> datetime | None:
    return restore_stored_utc(row.end_at_utc)


def _validated_intervals(
    side: _StoredSleepSide,
    *,
    rows: Sequence[GarminSleepStageInterval | GoogleSleepInterval] | None = None,
) -> _ValidatedIntervals:
    values = tuple(side.stages if rows is None else rows)
    if not values:
        return _ValidatedIntervals(values, "stage_collection_empty")
    previous_start: datetime | None = None
    previous_end: datetime | None = None
    for expected_ordinal, row in enumerate(values):
        if row.ordinal != expected_ordinal:
            return _ValidatedIntervals(values, "stage_interval_order_invalid")
        if isinstance(row, GoogleSleepInterval):
            if row.interval_kind != "sleep_stage" or row.interval_state != _VALUE:
                return _ValidatedIntervals(values, "stage_interval_invalid")
            if row.start_state != _VALUE or row.end_state != _VALUE:
                return _ValidatedIntervals(values, "stage_interval_invalid")
        if row.start_precision != "instant" or row.end_precision != "instant":
            return _ValidatedIntervals(values, "stage_interval_temporal_precision_unavailable")
        start = _interval_start(row)
        end = _interval_end(row)
        if start is None or end is None:
            return _ValidatedIntervals(values, "stage_interval_temporal_precision_unavailable")
        if end <= start:
            return _ValidatedIntervals(values, "stage_interval_invalid")
        if previous_start is not None and start < previous_start:
            return _ValidatedIntervals(values, "stage_interval_order_invalid")
        if previous_end is not None and start < previous_end:
            return _ValidatedIntervals(values, "stage_interval_overlap")
        if previous_end is not None and start > previous_end:
            return _ValidatedIntervals(values, "stage_interval_gap")
        stage = getattr(row, "activity_level", None) or getattr(row, "stage_type", None)
        if not isinstance(stage, str) or stage.strip().upper() not in _STAGE_TARGETS:
            return _ValidatedIntervals(values, "stage_type_unmapped")
        previous_start = start
        previous_end = end
    return _ValidatedIntervals(values, None)


def _stage_rows_evidence(
    side: _StoredSleepSide,
    *,
    row: GarminRecordMetric | GoogleRecordMetric | None,
    field_state: GoogleSleepFieldState | None = None,
    rows: Sequence[GarminSleepStageInterval | GoogleSleepInterval] = (),
    exclusion_basis: str | None = None,
) -> SleepMetricEvidenceRef:
    metric_rows = (row,) if row is not None else ()
    intervals = tuple(rows)
    if side.provider == "google":
        intervals += _google_session_rows(side)
    return _evidence_for(
        side,
        metric_rows=metric_rows,
        interval_rows=intervals,
        field_state=field_state,
        exclusion_basis=exclusion_basis,
    )


def _stage_collection(
    side: _StoredSleepSide | None,
    *,
    require_google_success: bool = False,
) -> _StageCollection:
    if side is None:
        return _StageCollection(
            state=_MISSING,
            metric_row=None,
            field_state=None,
            validation=_ValidatedIntervals((), "persisted_record_missing"),
            reason="persisted_record_missing",
        )
    state, metric_row, state_reason = _stage_state_and_row(side)
    rows: tuple[GarminSleepStageInterval | GoogleSleepInterval, ...]
    if side.provider == "google":
        rows = tuple(
            row
            for row in side.stages
            if isinstance(row, GoogleSleepInterval) and row.interval_kind == "sleep_stage"
        )
    else:
        rows = tuple(
            row for row in side.stages if isinstance(row, GarminSleepStageInterval)
        )
    validation = _validated_intervals(side, rows=rows)
    reason = state_reason
    if state != _VALUE and reason is None:
        reason = {
            _MISSING: "stage_collection_missing",
            _NULL: "stage_collection_null",
            _INVALID: "stage_collection_invalid",
        }.get(state, "stage_collection_state_invalid")
    if state == _VALUE and metric_row is not None and metric_row.reason == "partial_collection":
        reason = "stage_collection_partial"
    elif state == _VALUE and validation.reason is not None:
        reason = validation.reason
    if state == _VALUE and reason is None:
        # Exact UTC comparisons: neither source documents a stage-gap tolerance.
        first = _interval_start(rows[0])
        last = _interval_end(rows[-1])
        if side.provider == "google":
            session_row, _, session_reason = _validated_google_session(side)
            if session_row is None or session_reason is not None:
                reason = "stage_session_boundary_unconfirmed"
            elif first != _interval_start(session_row) or last != _interval_end(session_row):
                reason = "stage_session_boundary_gap"
        else:
            start, end = garmin_confirmed_session_bounds(side.record, side.stages)
            if start is None or end is None:
                reason = "stage_session_boundary_unconfirmed"
            elif first != start or last != end:
                reason = "stage_session_boundary_gap"
    if (
        side.provider == "google"
        and require_google_success
        and state == _VALUE
        and validation.reason is None
        and _stage_status(side) != _GOOGLE_STAGE_SUCCESS
    ):
        reason = "stages_status_not_succeeded"
    return _StageCollection(
        state=state,
        metric_row=metric_row,
        field_state=side.field_state,
        validation=validation,
        reason=reason,
    )


def _stage_input_outcome(
    side: _StoredSleepSide | None,
    *,
    target: str,
    variant: str | None,
    collection: _StageCollection,
    comparison_basis: str,
) -> _MetricOutcome:
    if side is None:
        return _outcome_missing(
            provider="unknown",
            record_id=None,
            variant=variant,
            reason="persisted_record_missing",
            unit="seconds",
        )
    row = collection.metric_row
    field_state = collection.field_state
    evidence = _stage_rows_evidence(
        side,
        row=row,
        field_state=field_state,
        rows=collection.validation.rows,
        exclusion_basis=collection.reason,
    )
    field_path = row.field_path if row is not None else "sleep.stages"
    if collection.state != _VALUE:
        return _MetricOutcome(
            state=collection.state,
            value=None,
            unit="seconds",
            field_path=field_path,
            reason=collection.reason,
            eligible=False,
            variant=variant,
            comparison_basis=None,
            evidence=evidence,
        )
    if collection.reason is not None:
        return _MetricOutcome(
            state=collection.state,
            value=None,
            unit="seconds",
            field_path=field_path,
            reason=collection.reason,
            eligible=False,
            variant=variant,
            comparison_basis=comparison_basis,
            evidence=evidence,
            exclusion_basis=collection.reason,
        )
    if not side.evidence.immutable:
        reason = side.evidence.exclusion_basis or "immutable_input_evidence_unavailable"
        return _MetricOutcome(
            state=collection.state,
            value=None,
            unit="seconds",
            field_path=field_path,
            reason=reason,
            eligible=False,
            variant=variant,
            comparison_basis=comparison_basis,
            evidence=replace(evidence, exclusion_basis=reason),
            exclusion_basis=reason,
        )
    target_rows: list[GarminSleepStageInterval | GoogleSleepInterval] = []
    recognized_rows = 0
    for interval in collection.validation.rows:
        stage_type = getattr(interval, "activity_level", None)
        if stage_type is None:
            stage_type = getattr(interval, "stage_type", None)
        normalized = stage_type.strip().upper() if isinstance(stage_type, str) else None
        if normalized in _STAGE_TARGETS:
            recognized_rows += 1
            if normalized == target:
                target_rows.append(interval)
    if recognized_rows == 0:
        reason = "stage_type_unmapped"
        return _MetricOutcome(
            state=collection.state,
            value=None,
            unit="seconds",
            field_path=field_path,
            reason=reason,
            eligible=False,
            variant=variant,
            comparison_basis=comparison_basis,
            evidence=replace(evidence, exclusion_basis=reason),
            exclusion_basis=reason,
        )
    if target == "AWAKE" and not target_rows:
        reason = "awake_collection_empty"
        return _MetricOutcome(
            state=collection.state,
            value=None,
            unit="seconds",
            field_path=field_path,
            reason=reason,
            eligible=False,
            variant=variant,
            comparison_basis=comparison_basis,
            evidence=replace(evidence, exclusion_basis=reason),
            exclusion_basis=reason,
        )
    total = _numeric_value(
        sum(
            (_interval_end(interval) - _interval_start(interval)).total_seconds()
            for interval in target_rows
            if _interval_start(interval) is not None and _interval_end(interval) is not None
        )
    )
    return _MetricOutcome(
        state=collection.state,
        value=total,
        unit="seconds",
        field_path=field_path,
        reason=None,
        eligible=True,
        variant=variant,
        comparison_basis=comparison_basis,
        evidence=evidence,
    )


def _summary_stage_input_outcome(
    side: _StoredSleepSide | None,
    *,
    target: str,
    variant: str | None,
) -> _MetricOutcome:
    if side is None or side.provider != "google":
        return _outcome_missing(
            provider="garmin",
            record_id=None,
            variant=variant,
            reason="summary_stage_evidence_unavailable",
            unit="seconds",
        )
    row = _metric_map(side.metrics).get("sleep_summary_stages")
    state, state_reason = _state_reason(row)
    evidence = _evidence_for(side, metric_rows=(row,) if row is not None else ())
    field_path = row.field_path if row is not None else "sleep.summary.stagesSummary"
    if state != _VALUE:
        return _MetricOutcome(
            state=state,
            value=None,
            unit="seconds",
            field_path=field_path,
            reason=state_reason,
            eligible=False,
            variant=variant,
            comparison_basis=None,
            evidence=evidence,
        )
    assert row is not None
    parsed = _json_object(row.collection_json)
    if not isinstance(parsed, list) or not parsed:
        reason = "stage_collection_empty" if parsed == [] else "summary_stage_collection_invalid"
        return _MetricOutcome(
            state=state,
            value=None,
            unit="seconds",
            field_path=field_path,
            reason=reason,
            eligible=False,
            variant=variant,
            comparison_basis="summary_only",
            evidence=replace(evidence, exclusion_basis=reason),
            exclusion_basis=reason,
        )
    target_minutes = 0
    target_present = False
    recognized_rows = 0
    for item in parsed:
        if not isinstance(item, Mapping):
            reason = "summary_stage_collection_invalid"
            return _MetricOutcome(
                state=state,
                value=None,
                unit="seconds",
                field_path=field_path,
                reason=reason,
                eligible=False,
                variant=variant,
                comparison_basis="summary_only",
                evidence=replace(evidence, exclusion_basis=reason),
                exclusion_basis=reason,
            )
        stage_type = item.get("type")
        minutes = _finite_number(item.get("minutes"))
        count = _finite_number(item.get("count"))
        if (
            not isinstance(stage_type, str)
            or minutes is None
            or count is None
            or minutes < 0
            or count < 0
        ):
            reason = "summary_stage_collection_invalid"
            return _MetricOutcome(
                state=state,
                value=None,
                unit="seconds",
                field_path=field_path,
                reason=reason,
                eligible=False,
                variant=variant,
                comparison_basis="summary_only",
                evidence=replace(evidence, exclusion_basis=reason),
                exclusion_basis=reason,
            )
        normalized = stage_type.strip().upper()
        if normalized in _STAGE_TARGETS:
            recognized_rows += 1
            if normalized == target:
                target_present = True
                target_minutes += int(minutes)
    if recognized_rows == 0:
        reason = "stage_type_unmapped"
        return _MetricOutcome(
            state=state,
            value=None,
            unit="seconds",
            field_path=field_path,
            reason=reason,
            eligible=False,
            variant=variant,
            comparison_basis="summary_only",
            evidence=replace(evidence, exclusion_basis=reason),
            exclusion_basis=reason,
        )
    if target == "AWAKE" and not target_present:
        reason = "awake_collection_empty"
        return _MetricOutcome(
            state=state,
            value=None,
            unit="seconds",
            field_path=field_path,
            reason=reason,
            eligible=False,
            variant=variant,
            comparison_basis="summary_only",
            evidence=replace(evidence, exclusion_basis=reason),
            exclusion_basis=reason,
        )
    if not side.evidence.immutable:
        reason = side.evidence.exclusion_basis or "immutable_input_evidence_unavailable"
        return _MetricOutcome(
            state=state,
            value=target_minutes * 60,
            unit="seconds",
            field_path=field_path,
            reason=reason,
            eligible=False,
            variant=variant,
            comparison_basis="summary_only",
            evidence=replace(evidence, exclusion_basis=reason),
            exclusion_basis=reason,
        )
    return _MetricOutcome(
        state=state,
        value=target_minutes * 60,
        unit="seconds",
        field_path=field_path,
        reason=None,
        eligible=True,
        variant=variant,
        comparison_basis="summary_only",
        evidence=evidence,
    )


def _summary_stage_unavailable_outcome(
    side: _StoredSleepSide,
    *,
    target: str,
    variant: str | None,
    reason: str,
) -> _MetricOutcome:
    """Retain summary evidence without treating it as stage proof."""

    outcome = _summary_stage_input_outcome(side, target=target, variant=variant)
    evidence = replace(outcome.evidence, exclusion_basis=reason)
    return replace(
        outcome,
        reason=reason,
        eligible=False,
        comparison_basis="summary_only",
        evidence=evidence,
        exclusion_basis=reason,
    )


def _google_session_rows(
    side: _StoredSleepSide | None,
) -> tuple[GoogleSleepInterval, ...]:
    if side is None or side.provider != "google":
        return ()
    return tuple(
        row
        for row in side.stages
        if isinstance(row, GoogleSleepInterval) and row.interval_kind == "sleep_session"
    )


def _validated_google_session(
    side: _StoredSleepSide | None,
) -> tuple[GoogleSleepInterval | None, str, str | None]:
    """Return one explicit Google session boundary, never a guessed boundary."""

    if side is None or side.provider != "google":
        return None, _MISSING, "persisted_record_missing"
    field_state = side.field_state
    state = field_state.sleep_interval_state if field_state is not None else _MISSING
    rows = _google_session_rows(side)
    if len(rows) > 1:
        return None, state, "sleep_session_ambiguous"
    if not rows:
        return None, state, "sleep_session_missing"
    row = rows[0]
    if row.interval_state != _VALUE:
        return row, row.interval_state, "sleep_session_state_invalid"
    if row.start_state != _VALUE or row.end_state != _VALUE:
        return row, state, "sleep_session_endpoint_invalid"
    if row.start_precision != "instant" or row.end_precision != "instant":
        return row, state, "timing_precision_unavailable"
    start = _interval_start(row)
    end = _interval_end(row)
    if start is None or end is None:
        return row, state, "timing_precision_unavailable"
    if end <= start:
        return row, state, "sleep_session_interval_invalid"
    return row, state, None


def _google_timing_outcome(
    side: _StoredSleepSide | None,
    *,
    endpoint: str,
    variant: str | None,
) -> _MetricOutcome:
    row, state, reason = _validated_google_session(side)
    if side is None:
        return _outcome_missing(
            provider="google", record_id=None, variant=variant, reason="persisted_record_missing"
        )
    evidence = _evidence_for(side, interval_rows=(row,) if row is not None else ())
    if row is None:
        return _MetricOutcome(
            state=state,
            value=None,
            unit=_UTC_INSTANT,
            field_path=(
                "sleep.interval.startTime"
                if endpoint == "start"
                else "sleep.interval.endTime"
            ),
            reason=reason,
            eligible=False,
            variant=variant,
            comparison_basis="explicit_session_boundary",
            evidence=evidence,
            exclusion_basis=reason,
        )
    field_path = (
        row.start_source_utc_field
        if endpoint == "start"
        else row.end_source_utc_field
    ) or ("sleep.interval.startTime" if endpoint == "start" else "sleep.interval.endTime")
    value = _interval_start(row) if endpoint == "start" else _interval_end(row)
    encoded = _iso_utc(value)
    if reason is not None or encoded is None:
        reason = reason or "timing_precision_unavailable"
        return _MetricOutcome(
            state=state,
            value=encoded,
            unit=_UTC_INSTANT,
            field_path=field_path,
            reason=reason,
            eligible=False,
            variant=variant,
            comparison_basis="explicit_session_boundary",
            evidence=replace(evidence, exclusion_basis=reason),
            exclusion_basis=reason,
        )
    if not side.evidence.immutable:
        reason = side.evidence.exclusion_basis or "immutable_input_evidence_unavailable"
        return _MetricOutcome(
            state=state,
            value=encoded,
            unit=_UTC_INSTANT,
            field_path=field_path,
            reason=reason,
            eligible=False,
            variant=variant,
            comparison_basis="explicit_session_boundary",
            evidence=replace(evidence, exclusion_basis=reason),
            exclusion_basis=reason,
        )
    return _MetricOutcome(
        state=state,
        value=encoded,
        unit=_UTC_INSTANT,
        field_path=field_path,
        reason=None,
        eligible=True,
        variant=variant,
        comparison_basis="explicit_session_boundary",
        evidence=evidence,
    )


def _garmin_timing_outcome(
    side: _StoredSleepSide | None,
    *,
    endpoint: str,
    variant: str | None,
) -> _MetricOutcome:
    if side is None:
        return _outcome_missing(
            provider="garmin", record_id=None, variant=variant, reason="persisted_record_missing"
        )
    if endpoint == "start":
        record = side.record
        field_path = record.source_utc_field or record.source_field or "source_timestamp_utc"
        if record.temporal_precision == "instant" and record.source_timestamp_utc is not None:
            value = _iso_utc(record.source_timestamp_utc)
            reason = None if value is not None else "timing_precision_unavailable"
            basis = "explicit_record_boundary"
        elif record.temporal_precision in {"local", "date"}:
            value = _iso_utc(record.source_timestamp_utc)
            reason = "timing_precision_unavailable"
            basis = "persisted_temporal_evidence"
        elif record.temporal_precision == "unknown":
            value = None
            reason = "timing_missing"
            basis = "persisted_temporal_evidence"
        else:
            value = None
            reason = "timing_precision_invalid"
            basis = "persisted_temporal_evidence"
        evidence = _evidence_for(side)
        if reason is None and not side.evidence.immutable:
            reason = side.evidence.exclusion_basis or "immutable_input_evidence_unavailable"
        temporal_state = (
            _VALUE
            if record.temporal_precision in {"instant", "local", "date"}
            else _INVALID
            if record.temporal_precision not in {"unknown", "instant", "local", "date"}
            else _MISSING
        )
        return _MetricOutcome(
            state=temporal_state,
            value=value,
            unit=_UTC_INSTANT,
            field_path=field_path,
            reason=reason,
            eligible=reason is None,
            variant=variant,
            comparison_basis=basis,
            evidence=replace(evidence, exclusion_basis=reason),
            exclusion_basis=reason,
        )

    collection = _stage_collection(side)
    evidence = _stage_rows_evidence(
        side,
        row=collection.metric_row,
        field_state=collection.field_state,
        rows=collection.validation.rows,
        exclusion_basis=collection.reason,
    )
    if collection.state != _VALUE or collection.reason is not None:
        return _MetricOutcome(
            state=collection.state,
            value=None,
            unit=_UTC_INSTANT,
            field_path=(
                collection.metric_row.field_path
                if collection.metric_row
                else "sleep.stages"
            ),
            reason=collection.reason,
            eligible=False,
            variant=variant,
            comparison_basis="complete_stage_boundary",
            evidence=evidence,
            exclusion_basis=collection.reason,
        )
    if not side.evidence.immutable:
        reason = side.evidence.exclusion_basis or "immutable_input_evidence_unavailable"
        return _MetricOutcome(
            state=collection.state,
            value=None,
            unit=_UTC_INSTANT,
            field_path=(
                collection.metric_row.field_path
                if collection.metric_row
                else "sleep.stages"
            ),
            reason=reason,
            eligible=False,
            variant=variant,
            comparison_basis="complete_stage_boundary",
            evidence=replace(evidence, exclusion_basis=reason),
            exclusion_basis=reason,
        )
    last = collection.validation.rows[-1]
    value = _iso_utc(_interval_end(last))
    reason = None if value is not None else "timing_precision_unavailable"
    return _MetricOutcome(
        state=collection.state,
        value=value,
        unit=_UTC_INSTANT,
        field_path=(
            getattr(last, "end_source_utc_field", None)
            or getattr(last, "end_source_field", None)
            or "sleep.stages[-1].end_at_utc"
        ),
        reason=reason,
        eligible=reason is None,
        variant=variant,
        comparison_basis="complete_stage_boundary",
        evidence=replace(evidence, exclusion_basis=reason),
        exclusion_basis=reason,
    )


def _tib_outcome(
    side: _StoredSleepSide | None,
    *,
    variant: str | None,
) -> _MetricOutcome:
    if side is None:
        return _outcome_missing(
            provider="unknown", record_id=None, variant=variant, reason="persisted_record_missing"
        )
    if side.provider == "garmin":
        collection = _stage_collection(side)
        evidence = _stage_rows_evidence(
            side,
            row=collection.metric_row,
            field_state=collection.field_state,
            rows=collection.validation.rows,
            exclusion_basis=collection.reason,
        )
        if collection.state != _VALUE or collection.reason is not None:
            return _MetricOutcome(
                state=collection.state,
                value=None,
                unit="seconds",
                field_path=(
                    collection.metric_row.field_path
                    if collection.metric_row
                    else "sleep.stages"
                ),
                reason=collection.reason,
                eligible=False,
                variant=variant,
                comparison_basis="complete_stage_intervals",
                evidence=evidence,
                exclusion_basis=collection.reason,
            )
        if not side.evidence.immutable:
            reason = side.evidence.exclusion_basis or "immutable_input_evidence_unavailable"
            return _MetricOutcome(
                state=collection.state,
                value=None,
                unit="seconds",
                field_path=(
                    collection.metric_row.field_path
                    if collection.metric_row
                    else "sleep.stages"
                ),
                reason=reason,
                eligible=False,
                variant=variant,
                comparison_basis="complete_stage_intervals",
                evidence=replace(evidence, exclusion_basis=reason),
                exclusion_basis=reason,
            )
        total = _numeric_value(
            sum(
                (_interval_end(row) - _interval_start(row)).total_seconds()
                for row in collection.validation.rows
                if _interval_start(row) is not None and _interval_end(row) is not None
            )
        )
        return _MetricOutcome(
            state=collection.state,
            value=total,
            unit="seconds",
            field_path=(
                collection.metric_row.field_path
                if collection.metric_row
                else "sleep.stages"
            ),
            reason=None,
            eligible=True,
            variant=variant,
            comparison_basis="complete_stage_intervals",
            evidence=evidence,
        )

    # Google TIB is the persisted summary value, but it is not eligible from
    # duration alone: an explicit session boundary or a complete successful
    # typed stage collection must prove that the summary is in-bed time.
    summary_row = _metric_map(side.metrics).get("sleep_summary_minutes_in_sleep_period")
    summary_state, summary_reason = _state_reason(summary_row)
    session_row, _session_state, session_reason = _validated_google_session(side)
    explicit_boundary_ok = session_row is not None and session_reason is None
    typed_collection = _stage_collection(side, require_google_success=True)
    typed_proof_ok = (
        typed_collection.state == _VALUE
        and typed_collection.reason is None
        and bool(typed_collection.validation.rows)
    )
    evidence = _evidence_for(
        side,
        metric_rows=(summary_row,) if summary_row is not None else (),
        interval_rows=(
            (session_row,)
            if explicit_boundary_ok and session_row is not None
            else typed_collection.validation.rows
            if typed_proof_ok
            else ()
        ),
        field_state=side.field_state,
    )
    field_path = (
        summary_row.field_path
        if summary_row is not None
        else "sleep.summary.minutesInSleepPeriod"
    )
    if summary_state != _VALUE:
        return _MetricOutcome(
            state=summary_state,
            value=None,
            unit="seconds",
            field_path=field_path,
            reason=summary_reason,
            eligible=False,
            variant=variant,
            comparison_basis=None,
            evidence=evidence,
        )
    assert summary_row is not None
    raw_value = _finite_number(summary_row.value_number)
    if raw_value is None or summary_row.unit != "min":
        reason = "metric_value_invalid" if raw_value is None else "metric_unit_mismatch"
        return _MetricOutcome(
            state=summary_state,
            value=None,
            unit=summary_row.unit,
            field_path=field_path,
            reason=reason,
            eligible=False,
            variant=variant,
            comparison_basis=None,
            evidence=replace(evidence, exclusion_basis=reason),
            exclusion_basis=reason,
        )
    # Google defines this field as integral minutes between bedtime and wake.
    # No rounding rule is documented, so do not add a guessed +/- minute slack.
    normalized_value = _finite_number(raw_value * 60)
    quality_reason = None
    if normalized_value is None:
        quality_reason = "metric_value_invalid"
    elif raw_value < 0:
        quality_reason = "duration_negative"
    elif not float(raw_value).is_integer():
        quality_reason = "duration_precision_invalid"
    elif explicit_boundary_ok and session_row is not None:
        bound = (_interval_end(session_row) - _interval_start(session_row)).total_seconds()
        if raw_value * 60 > bound:
            quality_reason = "duration_exceeds_confirmed_session"
    if quality_reason is not None:
        return _MetricOutcome(
            state=_INVALID, value=normalized_value, unit="seconds",
            field_path=field_path, reason=quality_reason, eligible=False, variant=variant,
            comparison_basis="summary_with_explicit_session_boundary"
            if explicit_boundary_ok else "summary_without_boundary",
            evidence=replace(evidence, exclusion_basis=quality_reason),
            exclusion_basis=quality_reason,
        )
    if explicit_boundary_ok:
        basis = "summary_with_explicit_session_boundary"
    elif typed_proof_ok:
        basis = "summary_with_complete_stage_collection"
    else:
        reason = (
            typed_collection.reason
            if typed_collection.reason in {
                "stage_collection_partial",
                "stage_interval_overlap",
                "stage_interval_invalid",
                "stage_interval_order_invalid",
                "stage_interval_temporal_precision_unavailable",
                "stage_interval_gap",
                "stage_type_unmapped",
                "stage_session_boundary_gap",
                "stage_session_boundary_unconfirmed",
            }
            else "tib_boundary_insufficient"
        )
        return _MetricOutcome(
            state=summary_state,
            value=_numeric_value(raw_value * 60),
            unit="seconds",
            field_path=field_path,
            reason=reason,
            eligible=False,
            variant=variant,
            comparison_basis="summary_without_boundary",
            evidence=replace(evidence, exclusion_basis=reason),
            exclusion_basis=reason,
        )
    if not side.evidence.immutable:
        reason = side.evidence.exclusion_basis or "immutable_input_evidence_unavailable"
        return _MetricOutcome(
            state=summary_state,
            value=_numeric_value(raw_value * 60),
            unit="seconds",
            field_path=field_path,
            reason=reason,
            eligible=False,
            variant=variant,
            comparison_basis=basis,
            evidence=replace(evidence, exclusion_basis=reason),
            exclusion_basis=reason,
        )
    return _MetricOutcome(
        state=summary_state,
        value=_numeric_value(raw_value * 60),
        unit="seconds",
        field_path=field_path,
        reason=None,
        eligible=True,
        variant=variant,
        comparison_basis=basis,
        evidence=evidence,
    )


def _duration_quality_reason(
    side: _StoredSleepSide, value: int | float, *, variant: str | None,
) -> str | None:
    """Revalidate saved evidence without rewriting its value, raw input or history."""
    sign_reason = duration_quality_reason(value)
    if sign_reason is not None:
        return sign_reason
    if side.provider == "google":
        if not float(value / 60).is_integer():
            return "duration_precision_invalid"
        row, _, reason = _validated_google_session(side)
        if row is not None and reason is None:
            bound = (_interval_end(row) - _interval_start(row)).total_seconds()
            if value > bound:
                return "duration_exceeds_confirmed_session"
    else:
        start, end = garmin_duration_session_bounds(side.record, side.stages, side.metrics)
        if start is not None and end is not None and value > (end - start).total_seconds():
            return "duration_exceeds_confirmed_session"
    tib = _tib_outcome(side, variant=variant)
    if tib.eligible and isinstance(tib.value, (int, float)) and value > tib.value:
        return "duration_exceeds_time_in_bed"
    return None


def _stage_projection_outcome(
    side: _StoredSleepSide | None,
    *,
    target: str,
    variant: str | None,
) -> _MetricOutcome:
    if side is None:
        return _outcome_missing(
            provider="unknown", record_id=None, variant=variant, reason="persisted_record_missing"
        )
    collection = _stage_collection(side)
    if side.provider != "google":
        return _stage_input_outcome(
            side,
            target=target,
            variant=variant,
            collection=collection,
            comparison_basis="typed_intervals",
        )
    # A typed Google collection is accepted only with STAGES and an explicit
    # successful stagesStatus.  Summary totals remain immutable evidence, but
    # never provide sufficient proof for a stage-derived comparison.
    if collection.state == _INVALID:
        return _stage_input_outcome(
            side,
            target=target,
            variant=variant,
            collection=collection,
            comparison_basis="typed_intervals",
        )
    if collection.validation.reason not in {None, "stage_collection_empty"}:
        return _stage_input_outcome(
            side,
            target=target,
            variant=variant,
            collection=collection,
            comparison_basis="typed_intervals",
        )
    if (
        collection.state == _VALUE
        and collection.validation.reason is None
        and collection.validation.rows
        and _stage_status(side) == _GOOGLE_STAGE_SUCCESS
    ):
        return _stage_input_outcome(
            side,
            target=target,
            variant=variant,
            collection=collection,
            comparison_basis="typed_intervals",
        )
    reason = (
        "stages_status_not_succeeded"
        if (
            collection.state == _VALUE
            and collection.validation.reason is None
            and collection.validation.rows
        )
        else "typed_stage_collection_required"
    )
    return _summary_stage_unavailable_outcome(
        side,
        target=target,
        variant=variant,
        reason=reason,
    )


def _dependency_unavailable(
    side: _StoredSleepSide | None,
    *,
    variant: str | None,
    reason: str,
    unit: str,
    metric_code: str,
) -> _MetricOutcome:
    if side is None:
        return _outcome_missing(
            provider="unknown", record_id=None, variant=variant, reason=reason, unit=unit
        )
    if metric_code.startswith("sleep_stage_") or metric_code == "sleep_awake_waso_seconds":
        state, row, _ = _stage_state_and_row(side)
        evidence = _stage_rows_evidence(
            side,
            row=row,
            field_state=side.field_state,
            rows=side.stages,
            exclusion_basis=reason,
        )
        return _MetricOutcome(
            state=state,
            value=None,
            unit=unit,
            field_path=row.field_path if row is not None else "sleep.stages",
            reason=reason,
            eligible=False,
            variant=variant,
            comparison_basis=None,
            evidence=evidence,
            exclusion_basis=reason,
        )
    return _outcome_missing(
        provider=side.provider,
        record_id=side.record.id,
        variant=variant,
        reason=reason,
        evidence=side.evidence,
        unit=unit,
        state=_VALUE,
        exclusion_basis=reason,
    )


def _excluded_stage_outcome(
    side: _StoredSleepSide | None,
    *,
    variant: str | None,
) -> _MetricOutcome:
    return _dependency_unavailable(
        side,
        variant=variant,
        reason="classic_sleep_excludes_stage_metric",
        unit="seconds",
        metric_code="sleep_stage_excluded",
    )


def _with_variant_gate(
    outcome: _MetricOutcome,
    *,
    variant: str | None,
) -> _MetricOutcome:
    if variant is not None or not outcome.eligible:
        return outcome
    reason = "sleep_type_unavailable"
    return replace(
        outcome,
        reason=reason,
        eligible=False,
        exclusion_basis=reason,
        evidence=replace(outcome.evidence, exclusion_basis=reason),
    )


def _state_reason(row: GarminRecordMetric | GoogleRecordMetric | None) -> tuple[str, str | None]:
    if row is None:
        return _MISSING, "metric_row_missing"
    state = str(row.state)
    return state, row.reason or {
        _MISSING: "metric_missing",
        _NULL: "metric_null",
        _INVALID: "metric_invalid",
    }.get(state)


def _empty_evidence(provider: str, record_id: str | None = None) -> SleepMetricEvidenceRef:
    return SleepMetricEvidenceRef(
        provider=provider,
        source_id=None,
        source_instance_id=None,
        source_class=None,
        source_kind=None,
        record_id=record_id,
        idempotency_key=None,
        raw_payload_id=None,
        content_hash=None,
        observation_id=None,
        observation_key=None,
        normalization_provenance={
            "status": "unavailable",
            "record_id": record_id,
            "normalization_fingerprint": stable_manifest_hash(
                {"provider": provider, "record_id": record_id, "status": "unavailable"}
            ),
        },
        immutable=False,
    )


def _metric_input(
    *,
    provider: str,
    record_id: str | None,
    outcome: _MetricOutcome,
) -> SleepMetricInputDTO:
    return SleepMetricInputDTO(
        provider=provider,
        record_id=record_id,
        state=outcome.state,
        value=outcome.value,
        unit=outcome.unit,
        field_path=outcome.field_path,
        reason=outcome.reason,
        eligible=outcome.eligible,
        is_zero=outcome.eligible and outcome.value == 0,
        variant=outcome.variant,
        comparison_basis=outcome.comparison_basis,
        evidence=outcome.evidence,
        exclusion_basis=outcome.exclusion_basis,
    )
