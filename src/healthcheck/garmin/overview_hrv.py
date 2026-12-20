"""Optional details from the single Garmin HRV snapshot selected by Overview."""

import re
from hashlib import sha256
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session

from healthcheck.db.models import (
    GarminRawPayload,
    GarminRecordMetric,
    GarminSourceRecord,
    RawArtifact,
)
from healthcheck.garmin.normalization import _parse_hrv_calendar
from healthcheck.garmin.observed_steps import _decode
from healthcheck.garmin.storage import ContentAddressedGarminPayloadStore
from healthcheck.runtime import RuntimePaths

MAX_HRV_BYTES = 1024 * 1024


def _milliseconds(value: object) -> int | None:
    return value if type(value) is int and 0 <= value < 2**31 else None


def read_overview_hrv_details(
    session: Session, paths: RuntimePaths, record: GarminSourceRecord, metric: GarminRecordMetric,
) -> dict:
    return read_hrv_details(session, paths.root, record, metric)


def read_hrv_details(session: Session, profile: Path, record: GarminSourceRecord,
                     metric: GarminRecordMetric) -> dict:
    """Enrich a usable weekly cell without searching other records or replacing it."""
    if (
        record.stream_code != "daily_health" or record.surface_code != "hrv_status"
        or metric.capability_code != "hrv_status"
        or metric.field_path != "payload.hrvSummary.weeklyAvg"
    ):
        return {}

    artifact = session.execute(
        select(RawArtifact.content_hash, RawArtifact.relative_storage_path, RawArtifact.byte_size)
        .join(GarminRawPayload, GarminRawPayload.raw_artifact_id == RawArtifact.id)
        .where(
            GarminRawPayload.id == record.raw_payload_id,
            GarminRawPayload.garmin_source_id == record.garmin_source_id,
            GarminRawPayload.stream_code == record.stream_code,
            GarminRawPayload.payload_format == "json",
            GarminRawPayload.content_hash == RawArtifact.content_hash,
            RawArtifact.kind == "garmin_payload",
            RawArtifact.media_type == "application/json",
        )
    ).one_or_none()
    if artifact is None:
        return {}
    digest, relative, size = artifact
    if (
        type(size) is not int or not 0 < size <= MAX_HRV_BYTES
        or not isinstance(digest, str) or not re.fullmatch("[0-9a-f]{64}", digest)
        or relative != f"payloads/{digest[:2]}/{digest}.json"
    ):
        return {}
    try:
        root = profile / "artifacts"
        if (root / relative).resolve() != root / relative:
            return {}
        content = ContentAddressedGarminPayloadStore(root).read(relative, max_bytes=size)
    except (OSError, RuntimeError, ValueError):
        return {}
    if len(content) != size or sha256(content).hexdigest() != digest:
        return {}

    original, _ = _decode(content)
    if original is None or not isinstance(summary := original.get("hrvSummary"), dict):
        return {}
    # Require the nested date itself as well as agreement with any other calendar fields.
    if (
        "calendarDate" not in summary
        or _parse_hrv_calendar(original, "payload")[0].local_date != record.source_local_date
        or _milliseconds(summary.get("weeklyAvg")) != metric.value_number
    ):
        return {}
    details = {}
    night = _milliseconds(summary.get("lastNightAvg"))
    if night is not None:
        details["last_night_ms"] = night
    baseline = summary.get("baseline")
    if isinstance(baseline, dict):
        low = _milliseconds(baseline.get("balancedLow"))
        high = _milliseconds(baseline.get("balancedUpper"))
        if low is not None and high is not None and low <= high:
            details["weekly_range_ms"] = (low, high)
    return details
