"""Optional Garmin recommendation for one already selected night on /sleep."""

import re
from datetime import date
from hashlib import sha256

from sqlalchemy import select
from sqlalchemy.orm import Session

from healthcheck.analytics.sleep_source_view import resolve_source_sleep_point
from healthcheck.db.models import (
    GarminPayloadObservation,
    GarminRawPayload,
    GarminSleepRecord,
    GarminSourceRecord,
    RawArtifact,
)
from healthcheck.garmin.observed_steps import _decode
from healthcheck.garmin.storage import ContentAddressedGarminPayloadStore
from healthcheck.runtime import RuntimePaths

MAX_SLEEP_BYTES = 1024 * 1024


def add_sleep_need(
    session: Session, paths: RuntimePaths, packet: dict, *, source_id: str, day: date,
    requested_record: str | None = None,
) -> None:
    """Keep the original selection and all its metrics, including on evidence failure."""
    if packet["provider"] != "garmin" or len(packet["sources"]) != 1:
        return
    source = packet["sources"][0]
    if source["source"]["source_id"] != source_id or source["ambiguous"]:
        return
    point = resolve_source_sleep_point(source, provider="garmin")
    if point["state"] != "value" or (
        requested_record is not None and requested_record != point["record_id"]
    ):
        return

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
        return
    original = _read_original(paths, *artifact)
    dto = original.get("dailySleepDTO")
    if not isinstance(dto, dict) or not isinstance(need := dto.get("sleepNeed"), dict):
        return
    calendar = day.isoformat()
    if (
        dto.get("calendarDate") != calendar or need.get("calendarDate") != calendar
        or any(original.get(key, calendar) != calendar for key in ("date", "calendarDate"))
        or type(dto.get("sleepTimeSeconds")) not in (int, float)
        or dto["sleepTimeSeconds"] != point["value"]
    ):
        return
    minutes = need.get("actual")
    if type(minutes) is int and 0 < minutes < 2**31:
        source["sessions"][0]["sleep_need_minutes"] = minutes


def _read_original(paths: RuntimePaths, digest: str, relative: str, size: int) -> dict:
    if (
        type(size) is not int or not 0 < size <= MAX_SLEEP_BYTES
        or not isinstance(digest, str) or not re.fullmatch("[0-9a-f]{64}", digest)
        or relative != f"payloads/{digest[:2]}/{digest}.json"
    ):
        return {}
    try:
        root = paths.root / "artifacts"
        if (root / relative).resolve() != root / relative:
            return {}
        content = ContentAddressedGarminPayloadStore(root).read(relative, max_bytes=size)
    except (OSError, RuntimeError, ValueError):
        return {}
    if len(content) != size or sha256(content).hexdigest() != digest:
        return {}
    original, _ = _decode(content)
    return original or {}
