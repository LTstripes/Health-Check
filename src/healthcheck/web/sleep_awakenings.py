"""Optional Google short-awakening markers for an already selected sleep session."""

import json
import re
from datetime import UTC, date, datetime
from hashlib import sha256
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session

from healthcheck.db.models import (
    GooglePayloadObservation,
    GoogleRawPayload,
    GoogleSleepRecord,
    GoogleSourceRecord,
    RawArtifact,
)
from healthcheck.google.contracts import FAMILY_GOOGLE_WEARABLES
from healthcheck.runtime import RuntimePaths

MAX_PAGE_BYTES = 1024 * 1024
MAX_SESSIONS = 25  # One Google sleep page.
MAX_INTERVALS = 512
_STAMP = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}"
    r"(?:\.[0-9]{1,6}0{0,3})?(?:Z|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])"
)


def _instant(value: object) -> datetime:
    if not isinstance(value, str) or not _STAMP.fullmatch(value):
        raise ValueError("unconfirmed sleep timestamp")
    return datetime.fromisoformat(value).astimezone(UTC)


def _bounds(interval: dict) -> tuple[datetime, datetime]:
    return _instant(interval["startTime"]), _instant(interval["endTime"])


def _object(pairs: list[tuple]) -> dict:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate JSON field")
    return result


def _points(root: Path, digest: str, relative: str, size: int) -> list:
    if (
        type(size) is not int or not 0 < size <= MAX_PAGE_BYTES
        or not isinstance(digest, str) or not re.fullmatch("[0-9a-f]{64}", digest)
        or relative != f"google/payloads/{digest[:2]}/{digest}.json"
    ):
        return []
    path = root / "artifacts" / relative
    if path.resolve() != path:
        return []
    with path.open("rb") as stream:
        content = stream.read(size + 1)
    if len(content) != size or sha256(content).hexdigest() != digest:
        return []
    points = json.loads(content, object_pairs_hook=_object)["dataPoints"]
    return points if isinstance(points, list) and len(points) <= MAX_SESSIONS else []


def _markers(points: list, external_id: str, metrics: dict) -> list[dict[str, str]]:
    # Reconcile pages can reorder sessions. Never use the saved array position.
    start = _instant(metrics["sleep_start_at"]["value"])
    end = _instant(metrics["sleep_end_at"]["value"])
    matches = [
        point for point in points if _bounds(point["sleep"]["interval"]) == (start, end)
    ]
    if (
        len(matches) != 1 or not external_id or matches[0].get("dataPointName") != external_id
        or sum(point.get("dataPointName") == external_id for point in points) != 1
    ):
        return []
    events = matches[0]["sleep"].get("shortAwakenings")
    if not isinstance(events, list) or len(events) > MAX_INTERVALS:
        return []
    # Google can include surrounding sleep intervals in this array. They aren't wakes.
    wakes = set()
    for event in events:
        if not isinstance(event, dict):
            return []
        if event.get("type") != "AWAKE":
            continue
        a, b = _bounds(event)
        if not start <= a < b <= end:
            return []
        wakes.add((a, b))
    return [{"start": a.isoformat(), "end": b.isoformat()} for a, b in sorted(wakes)]


def add_short_awakenings(
    session: Session, paths: RuntimePaths, packet: dict, *, day: date,
    requested_record: str | None = None,
) -> None:
    """Enrich only exact wearable sessions, without changing any saved metric."""
    if packet["provider"] != "google":
        return
    targets = {
        item["record_id"]: (source["source"]["source_id"], item)
        for source in packet["sources"]
        if source["source"]["source_instance_id"] == FAMILY_GOOGLE_WEARABLES
        and source["source"]["source_kind"] == "family_aggregate"
        for item in source["sessions"]
        if (requested_record is None or requested_record == item["record_id"])
        and all(item["metrics"][key]["eligible"] for key in ("sleep_start_at", "sleep_end_at"))
    }
    if not targets or len(targets) > MAX_SESSIONS:
        return
    record, raw, obs = GoogleSourceRecord, GoogleRawPayload, GooglePayloadObservation
    rows = session.execute(
        select(
            record.id, record.google_source_id, record.external_record_id, RawArtifact.content_hash,
            RawArtifact.relative_storage_path, RawArtifact.byte_size,
        )
        .join_from(record, GoogleSleepRecord, GoogleSleepRecord.record_id == record.id)
        .join(obs, obs.id == record.observation_id)
        .join(raw, raw.id == record.raw_payload_id)
        .join(RawArtifact, RawArtifact.id == raw.raw_artifact_id)
        .where(
            record.id.in_(targets), GoogleSleepRecord.wake_date == day,
            record.projection_status == "current", record.stream_code == "sleep",
            record.query_mode == "reconcile", record.data_source_family == FAMILY_GOOGLE_WEARABLES,
            record.external_record_id.is_not(None),
            obs.google_source_id == record.google_source_id, obs.stream_code == "sleep",
            obs.query_mode == record.query_mode,
            obs.data_source_family == record.data_source_family,
            obs.google_raw_payload_id == raw.id, obs.raw_artifact_id == raw.raw_artifact_id,
            obs.payload_format == "json", raw.google_source_id == record.google_source_id,
            raw.stream_code == "sleep", raw.payload_format == "json",
            raw.content_hash == RawArtifact.content_hash, RawArtifact.kind == "google_payload",
            RawArtifact.media_type == "application/json",
        )
    )
    for record_id, source_id, external_id, digest, relative, size in rows:
        expected_source, item = targets[record_id]
        if source_id != expected_source:
            continue
        try:
            points = _points(paths.root, digest, relative, size)
            markers = _markers(points, external_id, item["metrics"])
        except (OSError, RuntimeError, ValueError, KeyError, TypeError, OverflowError):
            continue  # An unavailable or malformed original must not hide the night.
        if markers:
            item["short_awakenings"] = markers
