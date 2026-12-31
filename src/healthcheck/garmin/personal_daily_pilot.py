"""Optional summary fields from the Steps GET. No transport, raw payload or Stable writes."""

import json
from collections import Counter
from datetime import date
from typing import Literal

from pydantic import AwareDatetime, BaseModel, Field, PositiveInt

from healthcheck.garmin import personal_steps_pilot as steps
from healthcheck.garmin.completed_steps_read import completion_boundary
from healthcheck.garmin.observed_steps import _calendar_date, _unique_object
from healthcheck.garmin.personal_api import PersonalError
from healthcheck.garmin.personal_daily import _identity

STATE = "personal_daily_pilot.json"
GROUPS = {
    "calories": ("burnedTotal", "burnedActive", "burnedResting"),
    "intensityMinutes": ("moderate", "vigorous", "goal"),
    "stress": (
        "avgLevel", "maxLevel", "totalDurationInMillis", "restDurationInMillis",
        "activityDurationInMillis", "uncategorizedDurationInMillis", "lowStressDurationInMillis",
        "mediumStressDurationInMillis", "highStressDurationInMillis",
    ),
    "bodyBattery": ("chargedValue", "drainedValue", "maxValue", "minValue", "latestValue"),
}
FIELDS = {f"{group}.{key}": (group, key) for group, keys in GROUPS.items() for key in keys}
LEVELS = {"avgLevel", "maxLevel", "maxValue", "minValue", "latestValue"}


class _Version(BaseModel, extra="forbid", strict=True):
    value: dict[str, int | None | Literal["missing", "invalid", "conflict"]]
    first_received_at: AwareDatetime
    received_at: AwareDatetime


class _Pilot(BaseModel, extra="forbid", strict=True):
    origin: Literal["garmin-personal-v2-dailysummaries"]
    source_id: str = Field(min_length=1)
    profile_pk: PositiveInt
    anchor_end: date
    days: dict[date, list[_Version]]
    last_success_at: AwareDatetime


def _valid(key, value):
    return type(value) is int and 0 <= value <= (100 if key in LEVELS else 2**31 - 1)


def _field(row, group, key):
    if group not in row:
        return "missing"
    obj = row[group]
    if obj is None:
        return None
    if not isinstance(obj, dict):
        return "invalid"
    if key not in obj:
        return "missing"
    value = obj[key]
    return value if value is None or _valid(key, value) else "invalid"


def _project(rows):
    by_day = {}
    for row in rows:
        values = by_day.setdefault(_calendar_date(row), {})
        for name, pair in FIELDS.items():
            value = _field(row, *pair)
            values[name] = value if values.get(name, value) == value else "conflict"
    return by_day


def _load(path, binding):
    if path.resolve() != path or (path.exists() and path.stat().st_nlink != 1):
        raise PersonalError("daily", "unsafe_path")
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return None
    json.loads(raw, object_pairs_hook=_unique_object)
    state = _Pilot.model_validate_json(raw)
    if (state.source_id, state.profile_pk, state.anchor_end) != (
        binding.source_id, binding.profile_pk, binding.anchor_end,
    ):
        raise PersonalError("daily", "identity_conflict")
    confirmed = set()
    for day, versions in state.days.items():
        previous = None
        for version in versions:
            if version.value.keys() != FIELDS.keys() or any(
                type(v) is int and not _valid(FIELDS[k][1], v) for k, v in version.value.items()
            ):
                raise ValueError
            if not (completion_boundary(day) <= version.first_received_at
                    <= version.received_at <= state.last_success_at):
                raise ValueError
            if previous and (previous.received_at >= version.first_received_at
                             or previous.value == version.value):
                raise ValueError
            previous = version
        if not versions:
            raise ValueError
        if versions[-1].received_at == state.last_success_at:
            confirmed.add(day)
    if not confirmed or confirmed != set(steps._week(max(confirmed))):
        raise ValueError
    return state


def _save(path, binding, days, summary, state):
    accounts = set()
    rows = summary["data"]
    if (_identity(summary, accounts) or any(_identity(row, accounts) for row in rows)
            or accounts != {binding.profile_pk}):
        raise PersonalError("daily", "identity_conflict")
    received = binding.last_success_at
    projected = _project(rows)
    if set(projected) != set(days) or any(completion_boundary(d) > received for d in days):
        raise PersonalError("daily", "invalid_window")
    if state is None:
        state = _Pilot(
            origin=binding.origin, source_id=binding.source_id, profile_pk=binding.profile_pk,
            anchor_end=binding.anchor_end, days={}, last_success_at=received,
        )
    elif received < state.last_success_at:
        raise PersonalError("daily", "invalid_receipt")
    elif received == state.last_success_at and any(
        d not in state.days or state.days[d][-1].received_at != received
        or state.days[d][-1].value != projected[d] for d in days
    ):
        raise PersonalError("daily", "conflicting_receipt")
    changed = 0
    for day, value in projected.items():
        versions = state.days.setdefault(day, [])
        if versions and versions[-1].value == value:
            versions[-1].received_at = received
        else:
            versions.append(_Version(value=value, first_received_at=received, received_at=received))
            changed += 1
    state.last_success_at = received
    steps._save(path, state)
    return state, changed


def _coverage(state, days):
    saved = [state.days[d][-1] for d in days if d in state.days]
    gaps = {}
    for name in FIELDS:
        counts = Counter(
            "null" if v.value[name] is None else v.value[name]
            for v in saved if type(v.value[name]) is not int
        )
        if counts:
            gaps[name] = dict(counts)
    return {
        "last_success_at": state.last_success_at,
        "saved_days": len(saved),
        "confirmed_days": sum(v.received_at == state.last_success_at for v in saved),
        "complete_days": sum(all(type(x) is int for x in v.value.values()) for v in saved),
        "gaps": gaps,
    }


def report(profile, binding, days, summary):
    """None reads offline. An empty dict indicates an unverified or failed acquisition."""
    path = profile / STATE
    try:
        state = _load(path, binding)
        if summary:
            state, changed = _save(path, binding, days, summary, state)
            coverage = _coverage(state, days)
            return dict(coverage, changed_days=changed,
                        status="partial" if coverage["gaps"] else "ok")
        coverage = _coverage(state, days) if state else {}
        status = "skipped" if summary is not None else "saved" if state else "empty"
        return dict(coverage, status=status)
    except PersonalError as exc:
        return {"status": "error", "error": exc.category}
    except (ValueError, OverflowError, RecursionError):
        return {"status": "error", "error": "invalid_state"}
    except Exception:
        return {"status": "error", "error": "unavailable"}
