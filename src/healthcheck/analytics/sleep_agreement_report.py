"""Read-only archive of frozen R05 observations and their provenance."""

from __future__ import annotations

import json
from collections import defaultdict
from collections.abc import Mapping
from datetime import date, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from healthcheck.analytics.sleep_pairing import ACCOUNT_WEARABLES_SLEEP_OBSERVATIONS
from healthcheck.db.models import (
    AgreementRun,
    AgreementRunExclusion,
    RunStatus,
)
from healthcheck.db.repositories import AgreementRunRepository

REPORT_CONTRACT_VERSION = "r05-05-sleep-agreement-report-v1"
ARCHIVE_VERSION = "sleep-agreement-archive-v1"
ACCOUNT_UNCERTAINTY_NOTICE = (
    "Source/device attribution and session role may be uncertain; "
    "not Garmin-vs-Fitbit/device agreement. Exploratory observations only, "
    "never eligible for canonical selection or the 42-night gate, "
    "and not evidence of device accuracy or interchangeability."
)


def _json_object(value: str, field_name: str) -> dict[str, Any]:
    try:
        decoded = json.loads(value)
    except (TypeError, json.JSONDecodeError) as exc:
        raise ValueError(f"persisted agreement {field_name} is malformed") from exc
    if not isinstance(decoded, dict):
        raise ValueError(f"persisted agreement {field_name} must be an object")
    return decoded


def _json_list(value: str, field_name: str) -> list[Any]:
    try:
        decoded = json.loads(value)
    except (TypeError, json.JSONDecodeError) as exc:
        raise ValueError(f"persisted agreement {field_name} is malformed") from exc
    if not isinstance(decoded, list):
        raise ValueError(f"persisted agreement {field_name} must be a list")
    return decoded


def _iso(value: date | datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


def _side_payload(side: Mapping[str, Any]) -> dict[str, Any]:
    """Expose metadata/value fields, never a raw provider payload body."""

    evidence = side.get("evidence")
    evidence = evidence if isinstance(evidence, Mapping) else {}
    provenance = evidence.get("normalization_provenance")
    provenance = provenance if isinstance(provenance, Mapping) else {}
    return {
        "provider": side.get("provider"),
        "record_id": side.get("record_id"),
        "state": side.get("state"),
        "value": side.get("value"),
        "unit": side.get("unit"),
        "field_path": side.get("field_path"),
        "reason": side.get("reason"),
        "eligible": side.get("eligible"),
        "is_zero": side.get("is_zero"),
        "variant": side.get("variant"),
        "comparison_basis": side.get("comparison_basis"),
        "exclusion_basis": side.get("exclusion_basis"),
        "evidence": {
            "source_id": evidence.get("source_id"),
            "source_instance_id": evidence.get("source_instance_id"),
            "source_class": evidence.get("source_class"),
            "source_kind": evidence.get("source_kind"),
            "record_id": evidence.get("record_id"),
            "observation_id": evidence.get("observation_id"),
            "observation_key": evidence.get("observation_key"),
            "field_paths": evidence.get("field_paths", []),
            "normalization_status": provenance.get("status"),
            "immutable": evidence.get("immutable"),
            "normalization_fingerprint": provenance.get("normalization_fingerprint"),
            "quality_inputs": evidence.get("quality_inputs"),
            "interval_snapshots": evidence.get("interval_snapshots"),
            "exclusion_basis": evidence.get("exclusion_basis"),
        },
    }


class SleepAgreementArchive:
    """Read validated snapshots without consulting live records or publishing new runs."""

    def __init__(self, session: Session):
        self.session = session
        self.repository = AgreementRunRepository(session)

    def index(self) -> dict[str, Any]:
        ids = self.session.scalars(
            select(AgreementRun.id)
            .where(AgreementRun.status == RunStatus.SUCCEEDED.value)
            .order_by(AgreementRun.completed_at.desc(), AgreementRun.id)
        ).all()
        runs = []
        for run_id in ids:
            try:
                run = self.repository.validate_published(run_id)
            except ValueError:
                # A corrupt entry must not hide other recoverable history.
                runs.append({"run_id": run_id, "available": False, "reason": "invalid_snapshot"})
            else:
                runs.append({"available": True, **self._run_payload(run)})
        return {"contract_version": ARCHIVE_VERSION, "runs": runs}

    def night_detail(
        self,
        run_id: str,
        *,
        wake_date: date | None = None,
        metric_code: str | None = None,
    ) -> dict[str, Any]:
        run = self.repository.get_by_id(run_id)
        if run is None or run.status != RunStatus.SUCCEEDED.value:
            raise KeyError(run_id)
        self.repository.validate_published(run_id)
        pairs = self.repository.pairs_for_run(run_id)
        exclusions = self.repository.exclusions_for_run(run_id)
        metrics = self.repository.metrics_for_run(run_id)
        metric_by_pair: dict[str, list[Any]] = defaultdict(list)
        for metric in metrics:
            if metric_code is not None and metric.metric_code != metric_code:
                continue
            metric_by_pair[metric.pair_id].append(metric)
        nights = []
        for pair in pairs:
            if wake_date is not None and pair.wake_date != wake_date:
                continue
            pair_json = _json_object(pair.pair_json, f"pair {pair.id}")
            nights.append(
                {
                    "wake_date": pair.wake_date.isoformat(),
                    "cohort": pair.cohort,
                    "source_class": pair.source_class,
                    "pair_key": pair.pair_key,
                    "source_attribution": {
                        "garmin": pair_json.get("garmin_source_eligibility"),
                        "google": pair_json.get("google_source_eligibility"),
                    },
                    "google_manually_edited": pair_json.get("google_manually_edited"),
                    **(
                        {
                            "uncertainty": pair_json.get("uncertainty"),
                            "uncertainty_notice": ACCOUNT_UNCERTAINTY_NOTICE,
                            "google_main_state": pair_json.get("google_main_state"),
                            "google_nap_state": pair_json.get("google_nap_state"),
                        }
                        if pair.cohort == ACCOUNT_WEARABLES_SLEEP_OBSERVATIONS
                        else {}
                    ),
                    "metrics": [self._metric_detail(metric) for metric in metric_by_pair[pair.id]],
                }
            )
        return {
            "contract_version": REPORT_CONTRACT_VERSION,
            "available": bool(nights or exclusions),
            "run": self._run_payload(run),
            "coverage": _json_list(run.coverage_json, "coverage"),
            "nights": nights,
            "exclusions": [self._exclusion_payload(run, item) for item in exclusions],
            "claims": {"accuracy": "not_assessed", "canonical_switch": "not_applied"},
        }

    @staticmethod
    def _run_payload(run: AgreementRun) -> dict[str, Any]:
        return {
            "run_id": run.id,
            "scope_key": run.scope_key,
            "cohort": run.cohort,
            "window_key": run.window_key,
            "requested_start_date": _iso(run.requested_start_date),
            "requested_end_date": _iso(run.requested_end_date),
            "completed_at": _iso(run.completed_at),
            "input_snapshot_hash": run.input_snapshot_hash,
            "pairing_version": run.pairing_version,
            "metric_version": run.metric_version,
            "statistic_version": run.statistic_version,
            "rule_name": run.rule_name,
            "rule_version": run.rule_version,
            "epoch_id": run.epoch_id,
            "pair_count": run.pair_count,
            "exclusion_count": run.exclusion_count,
            "metric_count": run.metric_count,
            "supersedes_run_id": run.supersedes_run_id,
            "drilldown_url": f"/api/agreement/report/{run.id}/nights",
        }

    @staticmethod
    def _metric_detail(metric: Any) -> dict[str, Any]:
        manifest = _json_object(metric.manifest_json, f"metric {metric.id}")
        return {
            "metric_code": metric.metric_code,
            "manifest_hash": metric.manifest_hash,
            "metric_definition": manifest.get("metric_definition"),
            "rule_version": manifest.get("rule_version"),
            "variant": metric.variant,
            "status": metric.status,
            "comparable": metric.comparable,
            "difference": metric.difference_number,
            "difference_unit": metric.difference_unit,
            "reason": metric.reason,
            "exclusion_basis": metric.exclusion_basis,
            "garmin": _side_payload(manifest.get("garmin", {})),
            "google": _side_payload(manifest.get("google", {})),
        }

    @staticmethod
    def _exclusion_payload(run: AgreementRun, item: AgreementRunExclusion) -> dict[str, Any]:
        frozen = _json_object(item.exclusion_json, "exclusion")
        return {"run_id": run.id, **frozen}
