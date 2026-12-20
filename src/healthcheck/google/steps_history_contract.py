"""One bounded dailyRollUp history response, shared by acquisition and offline replay."""

from dataclasses import dataclass, replace
from datetime import date, timedelta

from sqlalchemy import select

from healthcheck.db.models import GoogleNormalizationAttempt, GooglePayloadStatus, SyncRun
from healthcheck.db.repositories import canonical_json
from healthcheck.google.contracts import (
    FAMILY_GOOGLE_WEARABLES,
    GoogleStream,
    decode_count_sum_metric,
)
from healthcheck.google.identity import parse_steps_civil_endpoint
from healthcheck.google.normalization import (
    GoogleNormalizationDiagnostic,
    GoogleNormalizationResult,
    normalize_google_payload,
)
from healthcheck.google.projection_storage import read_projection
from healthcheck.google.steps import (
    IDENTITY,
    MAX_RESPONSE_BYTES,
    QUERY,
    StepsPlan,
)

CONTRACT = "google-steps-acquisition-history-v1"
NORMALIZATION = "google-steps-history-normalization-v1"
MAX_DAYS = 90
MAX_BATCHES = 2
DAY = timedelta(days=1)


@dataclass(frozen=True, slots=True)
class HistoryBatch:
    start: date
    end: date  # inclusive

    def __post_init__(self):
        if (
            type(self.start) is not date
            or type(self.end) is not date
            or self.end == date.max
            or not 1 <= self.days <= MAX_DAYS
        ):
            raise ValueError("invalid history batch")

    @property
    def days(self) -> int:
        return (self.end - self.start).days + 1

    def context(self) -> dict:
        context = StepsPlan(self.start).context(1)
        context["contract"] = CONTRACT
        context["request"]["range"]["end"] = StepsPlan(self.end).body()["range"]["end"]
        context["request"]["pageSize"] = self.days
        return context

    @classmethod
    def from_context(cls, context: dict) -> "HistoryBatch":
        try:
            bounds = context["request"]["range"]
            start = parse_steps_civil_endpoint(bounds["start"])[0]
            end = parse_steps_civil_endpoint(bounds["end"])[0]
            batch = cls(start, end - DAY)
            if canonical_json(context) == canonical_json(batch.context()):
                return batch
        except (KeyError, TypeError, OverflowError) as exc:
            raise ValueError("invalid history request context") from exc
        raise ValueError("invalid history request context")


def history_batches(start: str, end: str) -> tuple[HistoryBatch, ...]:
    first = StepsPlan.build(start, FAMILY_GOOGLE_WEARABLES).day
    last = StepsPlan.build(end, FAMILY_GOOGLE_WEARABLES).day
    days = (last - first).days + 1
    if not 1 <= days <= MAX_BATCHES * MAX_DAYS:
        raise ValueError("invalid history range")
    return tuple(
        HistoryBatch(first + DAY * i, first + DAY * (min(days, i + MAX_DAYS) - 1))
        for i in range(0, days, MAX_DAYS)
    )


def normalize_history(
    content: bytes, *, context, query=QUERY, identity=IDENTITY, normalization_contract_version=None
) -> GoogleNormalizationResult:
    batch = HistoryBatch.from_context(context)
    if query != QUERY or identity.source_instance_id != FAMILY_GOOGLE_WEARABLES:
        raise ValueError("Steps history source mismatch")
    result = normalize_google_payload(
        content,
        stream=GoogleStream.STEPS,
        query=query,
        source_identity=identity,
        source_contract_version=CONTRACT,
        normalization_contract_version=normalization_contract_version or NORMALIZATION,
        max_records=batch.days,
    )
    # Never project a prefix of a malformed page, even during a later replay.
    if result.status in {GooglePayloadStatus.PARTIAL, GooglePayloadStatus.INVALID}:
        return replace(result, status=GooglePayloadStatus.INVALID, records=())
    seen = set()
    missing = False
    for record in result.records:
        start, end = record.interval.start, record.interval.end
        day = start.local_date
        if (
            not batch.start <= day <= batch.end
            or day in seen
            or start.local_wall_time != f"{day.isoformat()}T00:00:00"
            or end.local_wall_time != f"{(day + DAY).isoformat()}T00:00:00"
        ):
            return replace(
                result,
                status=GooglePayloadStatus.INVALID,
                records=(),
                diagnostics=(
                    GoogleNormalizationDiagnostic(
                        "steps_request_mismatch", "Unexpected or repeated civil day"
                    ),
                ),
            )
        seen.add(day)
        missing |= decode_count_sum_metric(record.metrics[0]).value is None
    if len(content) > MAX_RESPONSE_BYTES:
        return replace(result, status=GooglePayloadStatus.INVALID, records=())
    if len(seen) != batch.days or missing:
        return replace(result, status=GooglePayloadStatus.PARTIAL)
    return result


def check_projection(session, observation, result):
    """Reproduce the immutable attempt before trusting or replaying a history page."""
    run = session.get(SyncRun, observation.sync_run_id) if observation.sync_run_id else None
    if run is None or run.stream_code != CONTRACT or run.completed_at is None:
        raise ValueError("history run mismatch")
    version = observation.normalization_contract_version
    attempt = session.scalars(
        select(GoogleNormalizationAttempt).where(
            GoogleNormalizationAttempt.observation_id == observation.id,
            GoogleNormalizationAttempt.normalization_contract_version == version,
        )
    ).one()
    if (
        observation.diagnostics_json != attempt.diagnostics_json
        or observation.google_source_id != attempt.google_source_id
        or observation.google_raw_payload_id != attempt.google_raw_payload_id
        or not observation.stream_code == attempt.stream_code == "steps"
        or not observation.query_mode == attempt.query_mode == QUERY.query_mode.value
        or not observation.data_source_family
        == attempt.data_source_family
        == FAMILY_GOOGLE_WEARABLES
        or not observation.source_contract_version == attempt.source_contract_version == CONTRACT
        or not observation.parse_status == attempt.parse_status == result.status.value
        or not observation.record_count == attempt.record_count == len(result.records)
        or read_projection(attempt)
        != canonical_json(replace(result, normalization_contract_version=version).as_dict())
    ):
        raise ValueError("Steps history original projection mismatch")
    return run
