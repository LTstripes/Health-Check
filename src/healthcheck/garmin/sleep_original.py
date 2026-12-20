"""Verify the saved Garmin original for one previously selected sleep point."""

import re
from datetime import date
from hashlib import sha256
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session

from healthcheck.db.models import (
    GarminPayloadObservation,
    GarminRawPayload,
    GarminSleepRecord,
    GarminSourceRecord,
    RawArtifact,
)
from healthcheck.garmin.observed_steps import _decode
from healthcheck.garmin.storage import ContentAddressedGarminPayloadStore

MAX_SLEEP_BYTES = 1024 * 1024


def read_selected_original(
    session: Session, profile: Path, point: dict, *, source_id: str, day: date,
) -> dict | None:
    """Stay in the caller's snapshot and fail closed without selecting another night."""
    if point["state"] != "value":
        return None
    record, raw, observation = GarminSourceRecord, GarminRawPayload, GarminPayloadObservation
    artifact = session.execute(
        select(RawArtifact.content_hash, RawArtifact.relative_storage_path, RawArtifact.byte_size)
        .select_from(record)
        .join(GarminSleepRecord, GarminSleepRecord.record_id == record.id)
        .join(raw, raw.id == record.raw_payload_id)
        .join(RawArtifact, RawArtifact.id == raw.raw_artifact_id)
        .where(
            record.id == point["record_id"], record.garmin_source_id == source_id,
            record.stream_code == "sleep", record.surface_code == "sleep",
            record.projection_status == "current", record.source_local_date == day,
            GarminSleepRecord.wake_date == day,
            raw.garmin_source_id == source_id, raw.stream_code == "sleep",
            raw.payload_format == "json", raw.content_hash == RawArtifact.content_hash,
            RawArtifact.kind == "garmin_payload", RawArtifact.media_type == "application/json",
            # Repeated acquisitions can share immutable bytes. Match the current projection.
            select(observation.id).where(
                observation.garmin_raw_payload_id == raw.id,
                observation.raw_artifact_id == raw.raw_artifact_id,
                observation.garmin_source_id == source_id, observation.stream_code == "sleep",
                observation.received_at == record.projection_observed_at,
                observation.payload_format == "json", observation.record_count == 1,
            ).exists(),
        )
    ).one_or_none()
    if artifact is None:
        return None
    original = _read_original(profile, *artifact)
    dto = original.get("dailySleepDTO")
    if not isinstance(dto, dict):
        return None
    calendar = day.isoformat()
    if (
        dto.get("calendarDate") != calendar
        or any(original.get(key, calendar) != calendar for key in ("date", "calendarDate"))
        or type(dto.get("sleepTimeSeconds")) not in (int, float)
        or dto["sleepTimeSeconds"] != point["value"]
    ):
        return None
    return original


def _read_original(profile: Path, digest: str, relative: str, size: int) -> dict:
    if (
        type(size) is not int or not 0 < size <= MAX_SLEEP_BYTES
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
    return original or {}
