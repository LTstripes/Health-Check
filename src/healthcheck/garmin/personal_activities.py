"""Explicit, read-only Garmin Personal activity-list comparison for seven completed dates."""

import hashlib
import json
import math
import re
from collections import Counter, defaultdict
from datetime import UTC, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from sqlalchemy import select

from healthcheck.activity_evidence import _start_endpoint
from healthcheck.analytics.garmin_activity_comparison import source_field_matches_reviewed
from healthcheck.chat_evidence import _read_session
from healthcheck.config import Settings
from healthcheck.db.models import (
    GarminRawPayload,
    GarminRecordMetric,
    GarminSource,
    GarminSourceRecord,
    RawArtifact,
)
from healthcheck.garmin import personal_api
from healthcheck.garmin.analytic_contract import (
    get_analytic_metric_definition,
    project_activity_metric_quality,
)
from healthcheck.garmin.completed_steps_read import DISPLAY_ZONE
from healthcheck.garmin.normalization import (
    GarminMetricDTO,
    apply_activity_metric_quality,
    parse_garmin_time,
)
from healthcheck.garmin.observed_steps import _reject_constant, _unique_object
from healthcheck.garmin.personal_api import PersonalError
from healthcheck.garmin.personal_steps import _Parser
from healthcheck.garmin.storage import ContentAddressedGarminPayloadStore
from healthcheck.runtime import resolve_runtime_paths

PATH = "/activitylist-service/activities/search/activities"
PAGE_SIZE = 20
MAX_PAGES = 5
MAX_SAVED = 100
MAX_SAVED_BYTES = 5 * 1024 * 1024
# Personal list fields only. In particular, no elapsed/moving duration or BMR aliases.
METRICS = {
    "duration": "duration_seconds",
    "distance": "distance_meters",
    "averageSpeed": "speed_mps",
    "avgPower": "power_watts",
    "averageHR": "heart_rate_bpm",
    "maxHR": "max_heart_rate_bpm",
    "aerobicTrainingEffect": "training_effect",
    "anaerobicTrainingEffect": "anaerobic_training_effect",
    "activityTrainingLoad": "acute_training_load",
    "calories": "session_total_calories",
}
ZONES = tuple(f"hrTimeInZone_{n}" for n in range(1, 6))


def _decode(raw: bytes, stage: str) -> list:
    try:
        items = json.loads(raw, object_pairs_hook=_unique_object, parse_constant=_reject_constant)
    except (ValueError, RecursionError):
        items = None
    if stage == "saved" and isinstance(items, dict):
        items = items.get("activities")
    if not isinstance(items, list):
        raise PersonalError(stage, "invalid_response")
    return items


def _valid_id(value):
    return type(value) is int and 0 < value < 2**63


def _version(row):
    # Compare whole JSON items independently of key order, keeping true, 1 and "1" distinct.
    return json.dumps(row, sort_keys=True)


def _check_owner(row, owners, stage):
    source = row.get("source")
    owner = row.get("ownerId")
    if source is not None and (not isinstance(source, str) or source.lower() != "garmin"):
        raise PersonalError(stage, "foreign_source")
    if owner is not None:
        if not _valid_id(owner) or (owners and owner not in owners):
            raise PersonalError(stage, "identity_conflict")
        owners.add(owner)


def _number(value, *, allow_zero=True):
    try:
        if type(value) in (int, float) and math.isfinite(value):
            if value > 0 or (allow_zero and value == 0):
                return "value", value
    except OverflowError:
        pass
    return "invalid", None


def _list_field(row, key):
    if key not in row:
        return "missing", None
    value = row[key]
    if value is None:
        return "null", None
    if key in {"deviceId", "timeZoneId"}:
        return ("value", value) if _valid_id(value) else ("invalid", None)
    if key == "trainingEffectLabel":
        if isinstance(value, str) and value.strip():
            return "value", value
        return "invalid", None
    if key == "startTimeGMT":
        # An instant, never a bare calendar date or an inferred zone for startTimeLocal.
        if isinstance(value, str) and re.fullmatch(
            r"[0-9]{4}-[0-9]{2}-[0-9]{2}[ T][0-9]{2}:[0-9]{2}:[0-9]{2}"
            r"(?:\.[0-9]{1,6})?(?:Z|\+00:00)?", value,
        ):
            instant = parse_garmin_time(value, source_field=key).measured_at_utc
            if instant is not None:
                return "value", instant
        return "invalid", None
    return _number(value, allow_zero=key != "vO2MaxValue")


def _personal_metrics(row):
    metrics = []
    for key, code in METRICS.items():
        definition = get_analytic_metric_definition(code)
        state, value = _list_field(row, key)
        metrics.append(
            GarminMetricDTO(definition.capability_code, code, key, state, value, definition.unit)
        )
    return {m.metric_code: m for m in apply_activity_metric_quality(metrics)}


def _activity_type(row):
    if "activityType" not in row:
        return "missing", None
    kind = row["activityType"]
    if isinstance(kind, dict):
        if "typeKey" not in kind:
            return "missing", None
        value = kind["typeKey"]
        if isinstance(value, str) and value.strip():
            return "value", value
        if value is None:
            return "null", None
    return ("null" if kind is None else "invalid"), None


def _fields(row, start, metrics):
    fields = {"activityType.typeKey": _activity_type(row), "startTimeLocal": ("value", start)}
    for key, code in METRICS.items():
        definition = get_analytic_metric_definition(code)
        metric = metrics.get(code)
        if metric is None:
            fields[key] = ("missing", None)
        elif metric.unit != definition.unit or not source_field_matches_reviewed(
            metric.field_path, definition.source_field_paths
        ):
            fields[key] = ("invalid", None)
        elif metric.state.value == "value":
            fields[key] = _number(metric.value)
        else:
            fields[key] = (metric.state.value, metric.value)
    # Read the actual session list. In particular the stored cadence projection
    # can originate from running steps/min, which cannot establish cycling rpm.
    for key in (
        "startTimeGMT", "bmrCalories", "vO2MaxValue", *ZONES,
        "averageBikingCadenceInRevPerMinute", "trainingEffectLabel", "deviceId", "timeZoneId",
    ):
        fields[key] = _list_field(row, key)
    return fields


def _originals(store, payload, artifact, source_id, remaining):
    if (
        payload is None
        or artifact is None
        or payload.garmin_source_id != source_id
        or payload.stream_code != "activity"
        or payload.payload_format != "json"
        or payload.content_hash != artifact.content_hash
    ):
        raise PersonalError("saved", "invalid_original")
    if artifact.byte_size > remaining:
        raise PersonalError("saved", "read_limit")
    content = store.read(artifact.relative_storage_path, max_bytes=artifact.byte_size)
    if (
        len(content) != artifact.byte_size
        or hashlib.sha256(content).hexdigest() != payload.content_hash
    ):
        raise PersonalError("saved", "invalid_original")
    grouped = defaultdict(list)
    for item in _decode(content, "saved"):
        if isinstance(item, dict):
            grouped[str(item.get("activityId"))].append(item)
    return grouped


def _saved_fields(record, row, metrics):
    if (
        record.record_status not in {"ok", "partial"}
        or not _start_endpoint(record, False)["eligible"]
        or not (record.source_local_field or "").endswith(".startTimeLocal")
        or not record.local_wall_time
    ):
        raise PersonalError("saved", "invalid_record")
    local = datetime.fromisoformat(record.local_wall_time)
    # The saved normalizer also accepted a flat type key. Personal requires the DTO.
    if isinstance(row.get("activityType"), str):
        row = {**row, "activityType": {"typeKey": row["activityType"].strip()}}
    if (
        local.date() != record.source_local_date
        or row.get("startTimeLocal") != record.source_local_timestamp
        or _activity_type(row)[1] != record.activity_type
    ):
        raise PersonalError("saved", "invalid_record")
    fields = _fields(row, local, project_activity_metric_quality(metrics))
    if fields["calories"] != _list_field(row, "calories"):
        raise PersonalError("saved", "calories_mismatch")
    # Reviewed aliases may supply the analytical projection even though the
    # Training view needs the native field. Show that discrepancy independently.
    for key in ("activityTrainingLoad", "aerobicTrainingEffect"):
        if key not in row and fields[key][0] == "value":
            fields[f"native.{key}"] = ("missing", None)
    return fields


def _saved(profile, source_id, start, end, owners):
    store = ContentAddressedGarminPayloadStore(profile / "artifacts")
    record = GarminSourceRecord
    current = (record.stream_code == "activity", record.projection_status == "current")
    with _read_session(profile) as session:
        choices = select(GarminSource.id).where(
            GarminSource.provider_code == "garmin_connect",
            GarminSource.id.in_(select(record.garmin_source_id).where(*current)),
        )
        if source_id is not None:
            choices = choices.where(GarminSource.id == source_id)
        sources = session.scalars(choices.limit(2)).all()
        if not sources:
            raise PersonalError("saved", "source_missing")
        if len(sources) != 1:
            raise PersonalError("saved", "source_selection_required")
        source_id = sources[0]
        # Unknown dates cannot establish absence. Do not read their historical payloads.
        undated = session.scalars(
            select(record.external_record_id)
            .where(
                *current, record.garmin_source_id == source_id, record.source_local_date.is_(None)
            )
            .limit(MAX_SAVED + 1)
        ).all()
        records = session.execute(
            select(record, GarminRawPayload, RawArtifact)
            .outerjoin(GarminRawPayload, GarminRawPayload.id == record.raw_payload_id)
            .outerjoin(RawArtifact, RawArtifact.id == GarminRawPayload.raw_artifact_id)
            .where(
                *current,
                record.garmin_source_id == source_id,
                record.source_local_date.between(start, end),
            )
            .limit(MAX_SAVED + 1)
        ).all()
        if len(records) > MAX_SAVED or len(undated) > MAX_SAVED:
            raise PersonalError("saved", "read_limit")
        metrics = defaultdict(list)
        for metric in session.scalars(
            select(GarminRecordMetric).where(
                GarminRecordMetric.record_id.in_([r.id for r, _, _ in records]),
                GarminRecordMetric.metric_code.in_(METRICS.values()),
            )
        ):
            metrics[metric.record_id].append(metric)
        saved = {}
        repeats = 0
        originals = {}
        remaining = MAX_SAVED_BYTES
        for r, payload, artifact in records:
            key = r.external_record_id
            if not key or not re.fullmatch(r"[1-9][0-9]{0,18}", key) or not _valid_id(int(key)):
                raise PersonalError("saved", "invalid_activity_id")
            if int(key) in saved or key in undated:
                raise PersonalError("saved", "duplicate_activity_id")
            if r.raw_payload_id not in originals:
                originals[r.raw_payload_id] = _originals(
                    store, payload, artifact, source_id, remaining
                )
                remaining -= artifact.byte_size
            matching = originals[r.raw_payload_id][key]
            # Persistence can fold identical activities into one current projection.
            for item in matching:
                _check_owner(item, owners, "saved")
            if len({_version(item) for item in matching}) != 1:
                raise PersonalError("saved", "invalid_original")
            repeats += len(matching) - 1
            saved[int(key)] = _saved_fields(r, matching[0], metrics[r.id])
        return saved, undated, repeats


def _personal(token, start, end, owners, report):
    rows = {}
    versions = {}
    ambiguous = set()
    for page in range(MAX_PAGES):
        path = f"{PATH}?startDate={start}&endDate={end}&start={page * PAGE_SIZE}&limit={PAGE_SIZE}"
        report["list_requests"] += 1
        items = _decode(personal_api._request("activities", path, token), "activities")
        previous = set(rows)
        for row in items:
            if isinstance(row, dict):
                _check_owner(row, owners, "activities")
        if len(items) > PAGE_SIZE:
            raise PersonalError("activities", "oversized_page")
        for row in items:
            if not isinstance(row, dict) or not _valid_id(row.get("activityId")):
                raise PersonalError("activities", "invalid_activity_id")
            key = row["activityId"]
            local = row.get("startTimeLocal")
            if not isinstance(local, str) or not re.fullmatch(
                r"[0-9]{4}-[0-9]{2}-[0-9]{2} [0-9]{2}:[0-9]{2}:[0-9]{2}", local
            ):
                raise PersonalError("activities", "invalid_local_start")
            try:
                clock = datetime.fromisoformat(local)
            except ValueError:
                raise PersonalError("activities", "invalid_local_start") from None
            if not start <= clock.date() <= end:
                raise PersonalError("activities", "outside_window")
            if key in previous:
                raise PersonalError("activities", "page_overlap")
            version = _version(row)
            if key in rows:
                if versions[key] != version:
                    ambiguous.add(key)
                else:
                    report["repeats"] += 1
            else:
                versions[key] = version
                rows[key] = _fields(row, clock, _personal_metrics(row))
        if len(items) < PAGE_SIZE:
            return rows, ambiguous
    raise PersonalError("activities", "page_limit")


def _compare_fields(saved, personal):
    result = {}
    for name, (old_state, old_value) in saved.items():
        state, value = personal[name.removeprefix("native.")]
        field = result[name] = {"saved": old_state, "personal": state}
        if old_state == "value" and old_value == 0:
            field["saved"] = "zero"
        if state == "value" and value == 0:
            field["personal"] = "zero"
        if (old_state == "value") != (state == "value"):
            field["comparison"] = "coverage_difference"
        elif old_state != "value":
            field["comparison"] = "unavailable"
        else:
            field["comparison"] = "preliminary_match" if old_value == value else "different"
    return result


def _now():
    return datetime.now(UTC)


def compare(profile: Path, source_id: str | None = None) -> dict:
    today = _now().astimezone(ZoneInfo(DISPLAY_ZONE)).date()
    start, end = today - timedelta(days=7), today - timedelta(days=1)
    owners = set()
    try:
        saved, undated, saved_repeats = _saved(profile, source_id, start, end, owners)
    except PersonalError:
        raise
    except Exception:
        raise PersonalError("saved", "read_failed") from None
    report = {
        "window": [start.isoformat(), end.isoformat()],
        "account_binding": "unverified",
        "undated_saved": len(undated),
        "saved_repeats": saved_repeats,
        "list_requests": 0,
        "repeats": 0,
    }
    token = personal_api.exchange_key(profile)
    try:
        personal, ambiguous = _personal(token, start, end, owners, report)
    except PersonalError as exc:
        if exc.category in {"foreign_source", "identity_conflict"}:
            report.update(status="identity_conflict", account_binding="conflict")
        else:
            report["status"] = "incomplete"
        report["error"] = exc.category
        return report
    ambiguous.update(key for key in personal if str(key) in undated)
    paired = (saved.keys() & personal.keys()) - ambiguous
    fields = [_compare_fields(saved[key], personal[key]) for key in sorted(paired)]
    outcomes = Counter(field["comparison"] for row in fields for field in row.values())
    saved_only = len(saved.keys() - personal.keys())
    personal_only = None if undated else len(personal.keys() - saved.keys() - ambiguous)
    if ambiguous:
        status = "ambiguous"
    elif saved_only or personal_only or outcomes["different"]:
        status = "different"
    elif outcomes["coverage_difference"]:
        status = "coverage_difference"
    elif undated:
        status = "unverified"
    else:
        status = "preliminary_match" if paired else "empty"
    report.update(
        status=status,
        saved_only=saved_only,
        personal_only=personal_only,
        ambiguous=len(ambiguous),
        field_counts=outcomes,
        comparisons=fields,
    )
    return report


def main(argv=None) -> int:
    parser = _Parser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--profile", type=Path, help="Local Health-Check data directory")
    sub = parser.add_subparsers(dest="action")
    check = sub.add_parser("compare", allow_abbrev=False, help="Compare saved and Personal lists")
    check.add_argument("--source-id", help="Exact saved Garmin source")
    args = parser.parse_args(argv)
    if not args.action:
        parser.print_help()
        return 0
    try:
        settings = Settings(data_dir=args.profile) if args.profile else Settings()
        report = compare(resolve_runtime_paths(settings).root, args.source_id)
        print(json.dumps(report, indent=2))
        return int(report["status"] in {"identity_conflict", "incomplete", "ambiguous"})
    except PersonalError as exc:
        print(json.dumps({"stage": exc.stage, "error": exc.category}))
    except Exception:
        print('{"stage": "comparison", "error": "unavailable"}')
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
