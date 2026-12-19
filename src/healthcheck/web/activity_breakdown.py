"""Read one saved session's energy split, pulse zones and Garmin VO₂ max estimate."""

import hashlib
import json
import math
from datetime import datetime
from decimal import Decimal
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session

from healthcheck.activity_evidence import _start_endpoint
from healthcheck.db.models import GarminRawPayload, GarminSourceRecord, RawArtifact
from healthcheck.garmin.observed_steps import _reject_constant, _unique_object
from healthcheck.garmin.storage import ContentAddressedGarminPayloadStore

_MAX_BYTES = 5 * 1024 * 1024


def _original(session: Session, artifacts: Path, detail: dict) -> dict | None:
    source, body = detail["source"], detail["session"]
    if (
        source["provider_code"] != "garmin_connect"
        or source["source_kind"] != "provider"
        or not body["external_record_id"]
    ):
        return None
    # Look for a second current projection even if it has a broken payload link.
    record = GarminSourceRecord
    matches = session.execute(
        select(record, GarminRawPayload, RawArtifact)
        .outerjoin(GarminRawPayload, GarminRawPayload.id == record.raw_payload_id)
        .outerjoin(RawArtifact, RawArtifact.id == GarminRawPayload.raw_artifact_id)
        .where(
            record.garmin_source_id == source["id"],
            record.stream_code == "activity",
            record.projection_status == "current",
            record.external_record_id == body["external_record_id"],
        )
        .limit(2)
    ).all()
    if len(matches) != 1:
        raise ValueError("ambiguous session")
    current, raw, artifact = matches[0]
    if (
        current.id != body["record_id"]
        or current.record_status not in {"ok", "partial"}
        or current.surface_code not in {None, "activities"}
        or raw is None
        or raw.garmin_source_id != source["id"]
        or raw.stream_code != "activity"
        or raw.payload_format != "json"
        or artifact is None
        or artifact.kind != "garmin_payload"
        or artifact.content_hash != raw.content_hash
        or type(artifact.byte_size) is not int
        or not 0 < artifact.byte_size <= _MAX_BYTES
    ):
        raise ValueError("invalid session evidence")
    if not current.source_local_timestamp:
        return None
    local = datetime.fromisoformat(current.source_local_timestamp).replace(tzinfo=None)
    if (
        not _start_endpoint(current, False)["eligible"]
        or current.source_local_field != "payload.activities.startTimeLocal"
        or local.date() != current.source_local_date
        or local.isoformat() != current.local_wall_time
    ):
        raise ValueError("ambiguous start")
    content = ContentAddressedGarminPayloadStore(artifacts).read(
        artifact.relative_storage_path, max_bytes=artifact.byte_size
    )
    digest = hashlib.sha256(content).hexdigest()
    if len(content) != artifact.byte_size or digest != raw.content_hash:
        raise ValueError("invalid session artifact")
    return _activity(content, current)


def _activity(content: bytes, current: GarminSourceRecord) -> dict:
    items = json.loads(content, object_pairs_hook=_unique_object, parse_constant=_reject_constant)
    if isinstance(items, dict):
        items = items.get("activities")
    if not isinstance(items, list):
        raise ValueError("expected activity list")
    found = None
    for item in items:
        if not isinstance(item, dict) or "activityId" not in item:
            continue
        if str(item["activityId"]) != current.external_record_id:
            continue
        # Keep distinct JSON types distinct, including booleans and numbers.
        if found is not None and (
            json.dumps(item, sort_keys=True) != json.dumps(found, sort_keys=True)
        ):
            raise ValueError("conflicting activity versions")
        found = item
    if found is None:
        raise ValueError("missing original")
    key = found["activityId"]
    sport = found.get("activityType")
    if isinstance(sport, dict):
        sport = sport.get("typeKey")
    if (
        type(key) is not int
        or not 0 < key < 2**63
        or str(found.get("source", "garmin")).lower() != "garmin"
        or found.get("startTimeLocal") != current.source_local_timestamp
        or sport != current.activity_type
    ):
        raise ValueError("session identity mismatch")
    return found


def _reading(value, *, allow_zero: bool = True) -> dict:
    if value is None:
        return {"state": "missing"}
    try:
        if type(value) in (int, float) and math.isfinite(value):
            if value > 0 or (allow_zero and value == 0):
                return {"state": "value", "value": value}
    except OverflowError:
        pass
    return {"state": "invalid"}


def _energy(total: dict, resting: dict) -> dict:
    if "invalid" in (total["state"], resting["state"]):
        return {"state": "invalid"}
    if "missing" in (total["state"], resting["state"]):
        return {"state": "missing"}
    if resting["value"] > total["value"]:
        return {"state": "conflict"}
    active = Decimal(str(total["value"])) - Decimal(str(resting["value"]))
    return {"state": "value", "active_kcal": float(active), "resting_kcal": resting["value"]}


def session_breakdown(session: Session, artifacts: Path, detail: dict) -> dict:
    """Only return allowlisted numbers, never original JSON, file paths or exception text."""
    try:
        item = _original(session, artifacts, detail)
    except (OSError, ValueError, RecursionError):
        return {"state": "conflict"}
    if item is None:
        return {"state": "unavailable"}
    saved = next(
        m
        for m in detail["session"]["metric_coverage"]
        if m["metric_code"] == "session_total_calories"
    )
    total = _reading(item.get("calories"))
    if total.get("value") != saved["value"] or (
        total["state"] == "value"
        and (
            saved["status"] not in {"usable", "zero", "partial"}
            or saved["unit"] is not None
            or saved["field_path"] != "payload.activities.calories"
        )
    ):
        return {"state": "conflict"}
    return {
        "state": "ok",
        "energy": _energy(total, _reading(item.get("bmrCalories"))),
        "zones_seconds": [_reading(item.get(f"hrTimeInZone_{n}")) for n in range(1, 6)],
        "vo2_max_ml_kg_min": _reading(item.get("vO2MaxValue"), allow_zero=False),
    }
