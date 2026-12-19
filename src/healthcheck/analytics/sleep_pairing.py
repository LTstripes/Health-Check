"""Eligibility and session roles of individual persisted sleep records."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace

from healthcheck.db.models import (
    GarminSource,
    GarminSourceRecord,
    GoogleMetricState,
    GoogleRecordMetric,
    GoogleRecordSourceEvidence,
    GoogleSource,
    GoogleSourceKind,
    GoogleSourceRecord,
)
from healthcheck.garmin.capabilities import VIVOACTIVE_5_DEVICE_CODE, VIVOACTIVE_5_MODEL
from healthcheck.google.contracts import (
    FAMILY_ALL_SOURCES,
    FAMILY_GOOGLE_SOURCES,
    FAMILY_GOOGLE_WEARABLES,
)

DEVICE_PAIR = "device_pair"
FAMILY_PAIR = "family_pair"
ACCOUNT_WEARABLES_SLEEP_OBSERVATIONS = "account_wearables_sleep_observations_v1"
ACCOUNT_SLEEP_PAIRING_VERSION = "r05-account-wearables-sleep-pairing-v1"
_UNATTRIBUTED_SOURCE_INSTANCE = "unattributed"
_CURRENT = "current"
_VALUE = GoogleMetricState.VALUE.value
_EXPLICIT_MAIN = "explicit_main"
_FALLBACK_MAIN = "fallback_main"
_UNCERTAIN_SESSION = "single_uncertain_session"


@dataclass(frozen=True, slots=True)
class SleepSourceEligibility:
    """One persisted record's source/cohort decision and exact evidence basis."""

    record_id: str
    source_id: str
    source_class: str
    cohort: str | None
    eligible: bool
    reason: str | None
    basis: Mapping[str, object] = field(default_factory=dict)

    def as_dict(self) -> dict[str, object]:
        return {
            "record_id": self.record_id,
            "source_id": self.source_id,
            "source_class": self.source_class,
            "cohort": self.cohort,
            "eligible": self.eligible,
            "reason": self.reason,
            "basis": dict(self.basis),
        }


def _garmin_source_eligibility(
    record: GarminSourceRecord, source: GarminSource, *, cohort: str = DEVICE_PAIR
) -> SleepSourceEligibility:
    basis = {
        "provider_code": source.provider_code,
        "source_kind": source.source_kind,
        "source_instance_id": source.source_instance_id,
        "device_attributed": source.device_attributed,
        "device_code": source.device_code,
        "device_model": source.device_model,
        "record_projection_status": record.projection_status,
    }
    if cohort == ACCOUNT_WEARABLES_SLEEP_OBSERVATIONS:
        eligible = source.provider_code == "garmin_connect" and source.source_kind in {
            "provider",
            "synthetic",
        }
        return SleepSourceEligibility(
            record.id,
            source.id,
            "garmin_account",
            cohort,
            eligible,
            None if eligible else "garmin_account_source_ineligible",
            basis,
        )
    if (
        source.provider_code != "garmin_connect"
        or not source.device_attributed
        or source.device_code != VIVOACTIVE_5_DEVICE_CODE
        or source.device_model != VIVOACTIVE_5_MODEL
    ):
        return SleepSourceEligibility(
            record.id,
            source.id,
            "garmin_source",
            None,
            False,
            "garmin_not_target_device",
            basis,
        )
    return SleepSourceEligibility(
        record.id,
        source.id,
        "garmin_vivoactive_5",
        DEVICE_PAIR,
        True,
        None,
        basis,
    )


def _google_source_eligibility(
    record: GoogleSourceRecord,
    source: GoogleSource,
    evidence: GoogleRecordSourceEvidence | None,
) -> SleepSourceEligibility:
    basis: dict[str, object] = {
        "google_source_kind": source.source_kind,
        "google_source_instance_id": source.source_instance_id,
        "google_data_source_name": source.data_source_name,
        "google_data_source_id": source.data_source_id,
        "google_source_platform": source.platform,
        "data_source_family": record.data_source_family,
        "record_source_evidence": None,
    }
    if source.source_kind == GoogleSourceKind.FAMILY_AGGREGATE.value:
        if source.source_instance_id == FAMILY_GOOGLE_WEARABLES:
            return SleepSourceEligibility(
                record.id,
                source.id,
                "google_wearables_family",
                FAMILY_PAIR,
                True,
                None,
                basis,
            )
        return SleepSourceEligibility(
            record.id,
            source.id,
            "excluded_family",
            None,
            False,
            _family_exclusion_reason(source.source_instance_id),
            basis,
        )
    if source.source_kind != GoogleSourceKind.DATA_SOURCE.value:
        return SleepSourceEligibility(
            record.id, source.id, "unknown_source", None, False, "google_source_kind_invalid", basis
        )
    if record.data_source_family in {FAMILY_ALL_SOURCES, FAMILY_GOOGLE_SOURCES}:
        return SleepSourceEligibility(
            record.id,
            source.id,
            "excluded_family",
            None,
            False,
            "google_family_excluded",
            basis,
        )
    if record.data_source_family == FAMILY_GOOGLE_WEARABLES:
        family_evidence = _decode_source_evidence(evidence) if evidence is not None else None
        if family_evidence is None or family_evidence.get("state") in {
            GoogleMetricState.MISSING.value,
            GoogleMetricState.NULL.value,
        }:
            basis["record_source_evidence"] = family_evidence
            return SleepSourceEligibility(
                record.id,
                source.id,
                "google_wearables_family",
                FAMILY_PAIR,
                True,
                None,
                basis,
            )
    if source.source_instance_id == _UNATTRIBUTED_SOURCE_INSTANCE:
        return SleepSourceEligibility(
            record.id, source.id, "unattributed", None, False, "google_source_unattributed", basis
        )
    target_source_state = _explicit_fitbit_target_source(source)
    basis["explicit_target_source"] = target_source_state
    if target_source_state == "missing":
        return SleepSourceEligibility(
            record.id,
            source.id,
            "google_data_source",
            None,
            False,
            "google_target_source_missing",
            basis,
        )
    if target_source_state == "ambiguous":
        return SleepSourceEligibility(
            record.id,
            source.id,
            "google_data_source",
            None,
            False,
            "google_target_source_ambiguous",
            basis,
        )
    if evidence is None:
        return SleepSourceEligibility(
            record.id,
            source.id,
            "google_data_source",
            None,
            False,
            "google_record_source_evidence_missing",
            basis,
        )
    decoded = _decode_source_evidence(evidence)
    basis["record_source_evidence"] = decoded
    if decoded is None:
        return SleepSourceEligibility(
            record.id,
            source.id,
            "google_data_source",
            None,
            False,
            "google_record_source_evidence_invalid",
            basis,
        )
    if decoded.get("state") != _VALUE:
        return SleepSourceEligibility(
            record.id,
            source.id,
            "google_data_source",
            None,
            False,
            "google_record_source_evidence_unavailable",
            basis,
        )
    fields = decoded.get("fields")
    values = _source_field_values(fields)
    platform = values.get("data_source_platform")
    manufacturer = values.get("data_source_device_manufacturer")
    display_name = values.get("data_source_device_display_name")
    if platform is None or platform.casefold() != "fitbit":
        return SleepSourceEligibility(
            record.id,
            source.id,
            "google_data_source",
            None,
            False,
            "google_source_not_fitbit",
            basis,
        )
    if manufacturer is not None and "fitbit" not in manufacturer.casefold():
        return SleepSourceEligibility(
            record.id,
            source.id,
            "google_data_source",
            None,
            False,
            "google_source_device_conflict",
            basis,
        )
    if manufacturer is None and display_name is None:
        return SleepSourceEligibility(
            record.id,
            source.id,
            "google_data_source",
            None,
            False,
            "google_source_device_metadata_missing",
            basis,
        )
    return SleepSourceEligibility(
        record.id,
        source.id,
        "fitbit_device",
        DEVICE_PAIR,
        True,
        None,
        basis,
    )


def _google_account_eligibility(
    decision: SleepSourceEligibility,
    source: GoogleSource,
    evidence: GoogleRecordSourceEvidence | None,
) -> SleepSourceEligibility:
    """Admit identified observations without claiming Fitbit/device attribution."""

    decoded = _decode_source_evidence(evidence) if evidence is not None else None
    if evidence is not None and (
        decoded is None or decoded.get("state") not in {_VALUE, "missing", "null"}
    ):
        return replace(
            decision,
            cohort=ACCOUNT_WEARABLES_SLEEP_OBSERVATIONS,
            eligible=False,
            reason="google_record_source_evidence_invalid",
            basis={**decision.basis, "record_source_evidence": decoded},
        )
    identified_source = (
        source.source_kind == GoogleSourceKind.DATA_SOURCE.value
        and bool(source.source_instance_id)
        and source.source_instance_id != _UNATTRIBUTED_SOURCE_INSTANCE
        and not source.source_instance_id.startswith("unattributed:")
    )
    if (
        decision.eligible
        or identified_source
        and decision.reason
        in {
            "google_target_source_missing",
            "google_record_source_evidence_missing",
            "google_record_source_evidence_unavailable",
            "google_source_not_fitbit",
            "google_source_device_metadata_missing",
        }
    ):
        return replace(
            decision,
            cohort=ACCOUNT_WEARABLES_SLEEP_OBSERVATIONS,
            eligible=True,
            reason=None,
            basis={
                **decision.basis,
                "record_source_evidence": decoded,
                "observation_rule": ACCOUNT_SLEEP_PAIRING_VERSION,
                "device_agreement_eligibility": decision.as_dict(),
            },
        )
    return replace(decision, cohort=ACCOUNT_WEARABLES_SLEEP_OBSERVATIONS)


def _explicit_fitbit_target_source(source: GoogleSource) -> str:
    """Classify persisted source identity without promoting record evidence."""

    if not source.source_instance_id or source.source_instance_id.startswith("unattributed:"):
        return "missing"
    labels = tuple(
        value.casefold()
        for value in (
            source.source_instance_id,
            source.data_source_name,
            source.data_source_id,
        )
        if isinstance(value, str) and value.strip()
    )
    target_labels = tuple("fitbit" in value for value in labels)
    if not any(target_labels):
        return "missing"
    if any(not is_target for is_target in target_labels):
        return "ambiguous"
    return "explicit"


def _family_exclusion_reason(source_instance_id: str) -> str:
    if source_instance_id == FAMILY_ALL_SOURCES:
        return "google_all_sources_excluded"
    if source_instance_id == FAMILY_GOOGLE_SOURCES:
        return "google_sources_excluded"
    return "google_family_not_target_wearables"


def _decode_source_evidence(row: GoogleRecordSourceEvidence) -> dict[str, object] | None:
    try:
        value = json.loads(row.evidence_json)
    except (TypeError, json.JSONDecodeError):
        return None
    if not isinstance(value, Mapping):
        return None
    return dict(value)


def _source_field_values(raw_fields: object) -> dict[str, str]:
    if not isinstance(raw_fields, list):
        return {}
    values: dict[str, str] = {}
    for item in raw_fields:
        if not isinstance(item, Mapping) or item.get("state") != _VALUE:
            continue
        code = item.get("metric_code")
        text = item.get("value_text")
        if isinstance(code, str) and isinstance(text, str) and text.strip():
            values[code] = text.strip()
    return values


def _metric_bool(metrics: Sequence[GoogleRecordMetric], code: str) -> bool | None:
    metric = next((item for item in metrics if item.metric_code == code), None)
    if metric is None or metric.state != _VALUE:
        return None
    if metric.value_text == "true":
        return True
    if metric.value_text == "false":
        return False
    return None


def _metric_state(metrics: Sequence[GoogleRecordMetric], code: str) -> str:
    metric = next((item for item in metrics if item.metric_code == code), None)
    return metric.state if metric is not None else GoogleMetricState.MISSING.value


def _google_observation_role(
    metrics: Sequence[GoogleRecordMetric],
) -> tuple[bool | None, str, str, str, bool | None, bool | None, str]:
    """Explicit non-nap main, else a candidate for the singleton-only fallback.

    Even an explicit main=false remains false: the fallback selects an
    observation, never promotes it to a proven overnight main session.
    """

    role = _google_main_role(metrics)
    if role[5] is True:
        return None, "google_nap_only", *role[2:6], ""
    if role[4] is True and role[5] is False:
        return True, "", *role[2:6], _EXPLICIT_MAIN
    return True, "", *role[2:6], _UNCERTAIN_SESSION


def _google_main_role(
    metrics: Sequence[GoogleRecordMetric],
) -> tuple[bool | None, str, str, str, bool | None, bool | None, str]:
    main_state = _metric_state(metrics, "sleep_metadata_main")
    nap_state = _metric_state(metrics, "sleep_metadata_nap")
    main_value = _metric_bool(metrics, "sleep_metadata_main")
    nap_value = _metric_bool(metrics, "sleep_metadata_nap")
    if nap_state == _VALUE and nap_value is True:
        return None, "google_nap_only", main_state, nap_state, main_value, nap_value
    if nap_state != _VALUE:
        return None, "google_nap_state_unknown", main_state, nap_state, main_value, nap_value
    if main_state == _VALUE and main_value is True and nap_value is False:
        return True, "", main_state, nap_state, main_value, nap_value, _EXPLICIT_MAIN
    if main_state in {GoogleMetricState.MISSING.value, GoogleMetricState.NULL.value}:
        return True, "", main_state, nap_state, main_value, nap_value, _FALLBACK_MAIN
    if main_state == _VALUE and main_value is False:
        return None, "google_non_main", main_state, nap_state, main_value, nap_value, ""
    return None, "google_main_state_invalid", main_state, nap_state, main_value, nap_value, ""
