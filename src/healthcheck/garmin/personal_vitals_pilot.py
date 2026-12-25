"""Garmin Personal vitals and an independently enabled SpO2 pilot for Windows Test."""

import json
from datetime import date, timedelta
from pathlib import Path
from typing import Annotated
from zoneinfo import ZoneInfo

from pydantic import AwareDatetime, BaseModel, Field, PositiveInt

from healthcheck.external_runtime_lock import (
    ExternalRuntimeOperationBusyError,
    ExternalRuntimeOperationLock,
)
from healthcheck.garmin import personal_api as api
from healthcheck.garmin import personal_steps_pilot as steps
from healthcheck.garmin.completed_steps_read import DISPLAY_ZONE, completion_boundary
from healthcheck.garmin.observed_steps import _calendar_date, _reject_constant, _unique_object
from healthcheck.garmin.personal_api import PersonalError
from healthcheck.garmin.personal_battery import fetch_battery
from healthcheck.garmin.personal_cardio import fetch_heart_rate, fetch_hrv, fetch_spo2
from healthcheck.garmin.personal_daily import _civil_bounds, _stamp
from healthcheck.garmin.personal_steps import _now, _Parser

STATE = "personal_vitals_pilot.json"
SPO2_STATE = "personal_spo2_pilot.json"
Metric = Annotated[int, Field(ge=0, lt=2**31)]
Level = Annotated[int | float, Field(ge=0, le=100)]


class _Record(BaseModel, extra="forbid", strict=True):
    pass


class _HRV(_Record):
    weeklyAvg: Metric | None
    lastNightAvg: Metric | None

    def has_data(self):
        return self.weeklyAvg is not None or self.lastNightAvg is not None


class _HeartRate(_Record):
    restingHeartRate: Metric | None
    heartRateValues: list[Annotated[tuple[int, Metric | None], Field(strict=False)]]

    def has_data(self):
        return self.restingHeartRate is not None or any(
            pulse is not None for _, pulse in self.heartRateValues
        )


class _Battery(_Record):
    bodyBatteryValuesArray: list[Annotated[tuple[int, Level], Field(strict=False)]]

    def has_data(self):
        return bool(self.bodyBatteryValuesArray)


class _Oxygen(_Record):
    averageSpO2: Level | None
    lastSevenDaysAvgSpO2: Level | None
    spO2HourlyAverages: list[Annotated[tuple[int, Level | None], Field(strict=False)]]

    def has_data(self):
        return (
            self.averageSpO2 is not None or self.lastSevenDaysAvgSpO2 is not None
            or any(level is not None for _, level in self.spO2HourlyAverages)
        )


STREAMS = {
    "hrv": ("garmin-personal-hrv-daily", _HRV),
    "heart_rate": ("garmin-personal-daily-heart-rate", _HeartRate),
    "body_battery": ("garmin-personal-body-battery-chunks-480", _Battery),
}
OXYGEN = {"spo2": ("garmin-personal-spo2-acclimation", _Oxygen)}
DEFINITIONS = STREAMS | OXYGEN


class _Version(_Record):
    value: _HRV | _HeartRate | _Battery | _Oxygen
    first_received_at: AwareDatetime
    received_at: AwareDatetime


class _Stream(_Record):
    origin: str
    days: dict[date, list[_Version]]
    last_success_at: AwareDatetime | None
    # Keep the old wire format for streams without unresolved Body Battery pairs.
    rejected_days: dict[date, AwareDatetime] = Field(
        default_factory=dict, exclude_if=lambda days: not days,
    )


class _Pilot(_Record):
    source_id: str = Field(min_length=1)
    profile_pk: PositiveInt
    anchor_end: date
    enabled: bool
    streams: dict[str, _Stream]


def _coordinates(day, value, received, seen):
    if isinstance(value, _HRV):
        return
    if isinstance(value, _Oxygen):
        points = value.spO2HourlyAverages
        if len(points) not in (23, 24, 25):
            raise ValueError
    elif isinstance(value, _HeartRate):
        points = value.heartRateValues
    else:
        points = value.bodyBatteryValuesArray
    start, end = _civil_bounds(day)
    previous = None
    for clock, _ in points:
        instant = _stamp(clock)
        if not instant or not start <= instant < end or instant > received:
            raise ValueError
        if clock in seen or (previous is not None and clock <= previous):
            raise ValueError
        if isinstance(value, _Oxygen) and previous is not None and clock - previous != 3_600_000:
            raise ValueError
        seen.add(clock)
        previous = clock


def _validate(name, stream):
    origin, model = DEFINITIONS[name]
    if stream.origin != origin or (stream.last_success_at and stream.last_success_at.utcoffset()):
        raise ValueError
    confirmed, seen = set(), set()
    for day, versions in stream.days.items():
        if not versions or stream.last_success_at is None:
            raise ValueError
        previous = None
        for version in versions:
            first, last = version.first_received_at, version.received_at
            if not isinstance(version.value, model) or first.utcoffset() or last.utcoffset():
                raise ValueError
            if not completion_boundary(day) <= first <= last <= stream.last_success_at:
                raise ValueError
            if previous and (previous.received_at >= first or previous.value == version.value):
                raise ValueError
            _coordinates(day, version.value, first, seen if version is versions[-1] else set())
            previous = version
        if versions[-1].received_at == stream.last_success_at:
            confirmed.add(day)
    if stream.rejected_days and (name != "body_battery" or not confirmed):
        raise ValueError
    for day, rejected_at in stream.rejected_days.items():
        if rejected_at.utcoffset() or not (
            completion_boundary(day) <= rejected_at <= stream.last_success_at
        ):
            raise ValueError
        if day in stream.days and stream.days[day][-1].received_at >= rejected_at:
            raise ValueError
        if rejected_at == stream.last_success_at:
            confirmed.add(day)
    if stream.last_success_at and (
        not confirmed or confirmed != set(steps._week(max(confirmed)))
    ):
        raise ValueError


def _load(path, streams=STREAMS):
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return None
    try:
        json.loads(raw, object_pairs_hook=_unique_object, parse_constant=_reject_constant)
        pilot = _Pilot.model_validate_json(raw)
        if pilot.streams.keys() != streams.keys():
            raise ValueError
        for name, stream in pilot.streams.items():
            _validate(name, stream)
        return pilot
    except (ValueError, RecursionError, OverflowError):
        raise PersonalError("pilot", "invalid_state") from None


def _confirm(name, stream, days, rows, at, rejected=()):
    received = _now()
    if not rows or len(rows) + len(rejected) != len(days) or set(rows).union(rejected) != set(days):
        raise PersonalError(name, "invalid_window")
    if received < at or (stream.last_success_at and received < stream.last_success_at):
        raise PersonalError(name, "invalid_receipt")
    if received == stream.last_success_at and set(rejected) != {
        day for day, stamp in stream.rejected_days.items() if stamp == received
    }:
        raise PersonalError(name, "conflicting_receipt")
    # Validate a whole replacement window before publishing even the first day.
    gaps = {day: stamp for day, stamp in stream.rejected_days.items() if day not in rows}
    gaps.update(dict.fromkeys(rejected, received))
    candidate = stream.model_copy(update={
        "days": stream.days.copy(), "last_success_at": received, "rejected_days": gaps,
    })
    changed = 0
    for day, row in rows.items():
        versions = stream.days.get(day, [])
        value = DEFINITIONS[name][1].model_validate(row)
        if versions and versions[-1].value == value:
            new = versions[-1].model_copy(update={"received_at": received})
            candidate.days[day] = [*versions[:-1], new]
        else:
            if received == stream.last_success_at:
                raise PersonalError(name, "conflicting_receipt")
            new = _Version(value=value, first_received_at=received, received_at=received)
            candidate.days[day] = [*versions, new]
            changed += 1
    _validate(name, candidate)
    return candidate, changed


def _import(profile, pilot, days, at, path, streams):
    key = api._key_path(profile)
    if key != profile / "garmin/auth/personal_key.json" or (
        key.exists() and key.stat().st_nlink != 1
    ):
        raise PersonalError("key", "unsafe_path")
    token = api.exchange_key(profile)
    results = {}
    for name in streams:
        stream = pilot.streams[name]
        rejected = []
        try:
            if name == "body_battery":
                if any(r.get("error") == "identity_conflict" for r in results.values()):
                    raise PersonalError(name, "identity_conflict")
                rows, rejected = fetch_battery(
                    token, days, pilot.profile_pk,
                    verified=any(r["status"] == "ok" for r in results.values()),
                )
            elif name == "spo2":
                rows = fetch_spo2(token, days, pilot.profile_pk)
            else:
                fetch = fetch_hrv if name == "hrv" else fetch_heart_rate
                rows = fetch(token, days, pilot.profile_pk)
            stream, changed = _confirm(name, stream, days, rows, at, rejected)
            pilot.streams[name] = stream
            results[name] = {"status": "ok", "changed_days": changed}
            if rejected:
                results[name].update(
                    status="partial", stage=name, error="ambiguous_pair", rejected_days=rejected,
                )
        except PersonalError as exc:
            results[name] = {"status": "error", "stage": exc.stage, "error": exc.category}
        except (ValueError, RecursionError, OverflowError):
            results[name] = {"status": "error", "stage": name, "error": "invalid_window"}
        results[name]["last_success_at"] = stream.last_success_at

    status = "failed"
    if any(r["status"] in ("ok", "partial") for r in results.values()):
        steps._save(path, pilot)
        status = "ok" if all(r["status"] == "ok" for r in results.values()) else "partial"
    return {"status": status, "window": [days[0], days[-1]], "streams": results}


def _read(pilot, day, end):
    if day is None or day > end:
        raise PersonalError("read", "completed_date_required")
    if not pilot.enabled:
        return {"date": day, "channel": "legacy", "state": "use_saved_application"}
    streams = {}
    for name, stream in pilot.streams.items():
        versions = stream.days.get(day, [])
        current = versions[-1] if versions else None
        state = "value" if current and current.value.has_data() else "no_data"
        streams[name] = {
            "origin": stream.origin,
            "state": state if current else "unavailable",
            "value": current.value.model_dump() if current else None,
            "versions": len(versions),
            "first_received_at": current.first_received_at if current else None,
            "received_at": current.received_at if current else None,
            "last_success_at": stream.last_success_at,
        }
        if day in stream.rejected_days:
            streams[name].update(state="unavailable", value=None, error="ambiguous_pair")
    return {"date": day, "channel": "personal", "streams": streams}


def _bound(profile, pilot, at, streams):
    # Steps supplies only the pinned binding. Its own mode and imported totals are irrelevant.
    binding = steps._load(profile / steps.STATE)
    if binding is None:
        raise PersonalError("saved", "steps_binding_required")
    if pilot is None:
        pilot = _Pilot(
            source_id=binding.source_id, profile_pk=binding.profile_pk,
            anchor_end=binding.anchor_end, enabled=True,
            streams={name: _Stream(origin=origin, days={}, last_success_at=None)
                     for name, (origin, _) in streams.items()},
        )
    if (
        (binding.source_id, binding.profile_pk, binding.anchor_end)
        != (pilot.source_id, pilot.profile_pk, pilot.anchor_end)
        or steps._binding(profile, pilot.source_id, pilot.anchor_end, at) != pilot.profile_pk
    ):
        raise PersonalError("saved", "identity_conflict")
    return pilot


def _run(profile, args, path):
    at = _now()
    end = at.astimezone(ZoneInfo(DISPLAY_ZONE)).date() - timedelta(days=1)
    streams = OXYGEN if args.spo2 else STREAMS
    pilot = _load(path, streams)
    if pilot is None and args.action != "enable":
        raise PersonalError("pilot", "not_configured")
    if args.action == "disable":
        pilot.enabled = False
        steps._save(path, pilot)
        return {"status": "disabled"}
    if args.action == "import" and not pilot.enabled:
        return {"status": "disabled"}
    if args.action == "enable" or pilot.enabled:
        pilot = _bound(profile, pilot, at, streams)
    if args.action == "enable":
        pilot.enabled = True
        steps._save(path, pilot)
        return {"status": "enabled"}
    if args.action == "read":
        return _read(pilot, _calendar_date({"calendarDate": args.date}), end)
    return _import(profile, pilot, steps._week(end), at, path, streams)


def main(argv=None) -> int:
    parser = _Parser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--profile", type=Path, required=True, help="Absolute Test profile path")
    parser.add_argument("--spo2", action="store_true", help="Use the separate SpO2 pilot only")
    sub = parser.add_subparsers(dest="action", required=True)
    sub.add_parser("enable", help="Use the fixed Test Steps binding offline")
    sub.add_parser("disable", help="Return to the saved application")
    sub.add_parser("import", help="Fetch seven completed Moscow days if enabled")
    read = sub.add_parser("read", allow_abbrev=False, help="Read one saved date offline")
    read.add_argument("--date", required=True, help="YYYY-MM-DD")
    args = parser.parse_args(argv)
    try:
        paths = steps._paths(args.profile)
        path = paths.root / (SPO2_STATE if args.spo2 else STATE)
        if path.resolve() != path or (path.exists() and path.stat().st_nlink != 1):
            raise PersonalError("profile", "unsafe_path")
        with ExternalRuntimeOperationLock(paths, allow_reentrant=False):
            report = _run(paths.root, args, path)
        print(json.dumps(report, default=lambda value: value.isoformat(), allow_nan=False))
        return int(report.get("status") in ("partial", "failed"))
    except PersonalError as exc:
        print(json.dumps({"stage": exc.stage, "error": exc.category}))
    except ExternalRuntimeOperationBusyError:
        print('{"stage": "pilot", "error": "busy"}')
    except Exception:
        print('{"stage": "pilot", "error": "unavailable"}')
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
