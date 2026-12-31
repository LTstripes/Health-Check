"""Explicit seven-day Garmin Personal Steps pilot for a restored Windows UAT profile."""

import json
from datetime import date, timedelta
from pathlib import Path
from typing import Literal
from uuid import uuid4
from zoneinfo import ZoneInfo

from pydantic import AwareDatetime, BaseModel, Field, NonNegativeInt, PositiveInt

from healthcheck.chat_evidence import _read_session
from healthcheck.config import Settings
from healthcheck.external_runtime_lock import (
    EXTERNAL_RUNTIME_LOCK_FILENAME,
    ExternalRuntimeOperationBusyError,
    ExternalRuntimeOperationLock,
)
from healthcheck.garmin import personal_api as api
from healthcheck.garmin.completed_steps_read import (
    DISPLAY_ZONE,
    completion_boundary,
    read_completed_steps_window,
)
from healthcheck.garmin.observed_steps import _calendar_date, _unique_object
from healthcheck.garmin.personal_api import PersonalError
from healthcheck.garmin.personal_steps import _now, _Parser, _rows, _SummaryStore
from healthcheck.runtime import resolve_runtime_paths

UAT = Path(r"D:\HealthCheck\uat")
STATE = "personal_steps_pilot.json"


class _Version(BaseModel, extra="forbid", strict=True):
    value: NonNegativeInt
    first_received_at: AwareDatetime
    received_at: AwareDatetime


class _Pilot(BaseModel, extra="forbid", strict=True):
    origin: Literal["garmin-personal-v2-dailysummaries"]
    source_id: str = Field(min_length=1)
    profile_pk: PositiveInt
    anchor_end: date
    enabled: bool
    days: dict[date, list[_Version]]
    last_success_at: AwareDatetime | None


def _paths(profile: Path):
    # Never consult a default profile or follow a UAT alias to Stable, even for the lock.
    if not profile.is_absolute() or profile.parent != UAT or not profile.is_dir():
        raise PersonalError("profile", "test_profile_required")
    paths = resolve_runtime_paths(Settings(data_dir=profile))
    if paths.root != profile or not paths.database.is_file():
        raise PersonalError("profile", "test_profile_required")
    for path in (paths.database, profile / EXTERNAL_RUNTIME_LOCK_FILENAME, profile / STATE):
        if path.resolve() != path or (path.exists() and path.stat().st_nlink != 1):
            raise PersonalError("profile", "unsafe_path")
    return paths


def _week(end):
    return tuple(end - timedelta(days=n) for n in reversed(range(7)))


def _load(path: Path) -> _Pilot | None:
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return None
    try:
        json.loads(raw, object_pairs_hook=_unique_object)
        pilot = _Pilot.model_validate_json(raw)
        confirmed = set()
        for day, versions in pilot.days.items():
            if not versions or pilot.last_success_at is None:
                raise ValueError
            previous = None
            for version in versions:
                if not completion_boundary(day) <= version.first_received_at <= version.received_at:
                    raise ValueError
                if previous and (previous.received_at >= version.first_received_at
                                 or previous.value == version.value):
                    raise ValueError
                previous = version
            if versions[-1].received_at > pilot.last_success_at:
                raise ValueError
            if versions[-1].received_at == pilot.last_success_at:
                confirmed.add(day)
        if pilot.last_success_at and (not confirmed or confirmed != set(_week(max(confirmed)))):
            raise ValueError
        return pilot
    except (ValueError, RecursionError, OverflowError):
        raise PersonalError("pilot", "invalid_state") from None


def _save(path: Path, pilot: BaseModel):
    temporary = path.with_name(f".{path.name}.{uuid4().hex}.tmp")
    try:
        with temporary.open("x", encoding="utf-8") as handle:
            handle.write(pilot.model_dump_json())
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def _legacy(profile, source_id, start, end, at):
    store = _SummaryStore(profile)
    with _read_session(profile) as session:
        window = read_completed_steps_window(
            session, payload_store=store, source_id=source_id,
            start_date=start, end_date=end, evaluated_at=at,
        )
    if not window.search_complete or not window.source_identity or not window.cells:
        raise PersonalError("saved", "source_unavailable")
    account = None
    for cell in window.cells:
        for evidence in cell.evidence:
            source, pk = store.origins.get(evidence.content_hash, (None, None))
            if source not in (None, "garmin") or pk is None or account not in (None, pk):
                raise PersonalError("saved", "identity_conflict")
            account = pk
    return window.cells, account


def _binding(profile, source_id, end, at):
    cells, pk = _legacy(profile, source_id, end - timedelta(days=6), end, at)
    if pk is None or not any(cell.state == "value" for cell in cells):
        raise PersonalError("saved", "identity_unverified")
    return pk


def _exchange(profile):
    key = api._key_path(profile)
    if key != profile / "garmin/auth/personal_key.json" or (
        key.exists() and key.stat().st_nlink != 1
    ):
        raise PersonalError("key", "unsafe_path")
    return api.exchange_key(profile)


def _import(profile, pilot, end, at, *, token=None, daily_summary=None):
    days = _week(end)
    if token is None:
        token = _exchange(profile)
    raw = api.fetch_steps("summaries", days[0], end, token)
    received = _now()
    counts, accounts, incomplete = _rows("summaries", raw, days)
    # The comparison accepts an omitted source. An import requires explicit Garmin rows.
    summary = json.loads(raw)
    rows = summary["data"]
    for row in rows:
        if isinstance(row, dict) and (pk := row.get("userProfilePk")) is not None:
            if type(pk) is not int or pk != pilot.profile_pk:
                raise PersonalError("summaries", "identity_conflict")
    if incomplete or any(row.get("source") is None for row in rows):
        raise PersonalError("summaries", "invalid_window")
    if any(accounts.get(day) != pilot.profile_pk for day in days):
        raise PersonalError("summaries", "identity_conflict")
    if received < at or (pilot.last_success_at and received < pilot.last_success_at):
        raise PersonalError("summaries", "invalid_receipt")

    # The combined job reads this model after a rejected import. Publish only saved state.
    candidate = pilot.model_copy(deep=True)
    changed = 0
    for day, (_, value) in counts.items():
        versions = candidate.days.setdefault(day, [])
        if versions and versions[-1].value == value:
            versions[-1].received_at = received
        else:
            if received == pilot.last_success_at:
                raise PersonalError("summaries", "conflicting_receipt")
            versions.append(_Version(value=value, first_received_at=received, received_at=received))
            changed += 1
    candidate.last_success_at = received
    _save(profile / STATE, candidate)
    pilot.days = candidate.days
    pilot.last_success_at = received
    if daily_summary is not None:
        daily_summary.update(summary)
    return {
        "status": "ok", "window": [days[0], end], "changed_days": changed,
        "last_success_at": received,
    }


def _read(profile, pilot, day, at):
    if day is None or day >= at.astimezone(ZoneInfo(DISPLAY_ZONE)).date():
        raise PersonalError("read", "completed_date_required")
    if not pilot.enabled:
        (cell,), account = _legacy(profile, pilot.source_id, day, day, at)
        if account not in (None, pilot.profile_pk):
            raise PersonalError("saved", "identity_conflict")
        return {
            "date": day, "channel": "legacy", "state": cell.state,
            "value": cell.value, "received_at": cell.latest_received_at,
        }
    versions = pilot.days.get(day, [])
    return {
        "date": day, "channel": "personal", "state": "value" if versions else "unavailable",
        "value": versions[-1].value if versions else None, "versions": len(versions),
        "received_at": versions[-1].received_at if versions else None,
        "last_success_at": pilot.last_success_at,
    }


def _run(profile, args):
    at = _now()
    end = at.astimezone(ZoneInfo(DISPLAY_ZONE)).date() - timedelta(days=1)
    path = profile / STATE
    pilot = _load(path)
    if pilot is None:
        if args.action != "enable":
            raise PersonalError("pilot", "not_configured")
        pilot = _Pilot(
            origin="garmin-personal-v2-dailysummaries",
            source_id=args.source_id, profile_pk=_binding(profile, args.source_id, end, at),
            anchor_end=end, enabled=True, days={}, last_success_at=None,
        )
    elif args.action == "disable":
        pilot.enabled = False
        _save(path, pilot)
        return {"status": "disabled"}
    elif args.action == "import" and not pilot.enabled:
        return {"status": "disabled"}
    elif ((args.action == "enable" and args.source_id != pilot.source_id)
          or _binding(profile, pilot.source_id, pilot.anchor_end, at) != pilot.profile_pk):
        raise PersonalError("saved", "identity_conflict")

    if args.action == "enable":
        pilot.enabled = True
        _save(path, pilot)
        return {"status": "enabled"}
    if args.action == "read":
        return _read(profile, pilot, _calendar_date({"calendarDate": args.date}), at)
    return _import(profile, pilot, end, at)


def main(argv=None) -> int:
    parser = _Parser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--profile", type=Path, required=True, help="Absolute Test profile path")
    sub = parser.add_subparsers(dest="action", required=True)
    enable = sub.add_parser("enable", allow_abbrev=False, help="Bind or re-enable offline")
    enable.add_argument("--source-id", required=True, help="Exact local GarminSource ID")
    sub.add_parser("disable", help="Switch reads back to saved completed Steps")
    sub.add_parser("import", help="Fetch seven completed Moscow days if enabled")
    read = sub.add_parser("read", allow_abbrev=False, help="Show one saved result offline")
    read.add_argument("--date", required=True, help="YYYY-MM-DD")
    args = parser.parse_args(argv)
    try:
        paths = _paths(args.profile)
        with ExternalRuntimeOperationLock(paths, allow_reentrant=False):
            report = _run(paths.root, args)
        print(json.dumps(report, default=lambda value: value.isoformat()))
        return 0
    except PersonalError as exc:
        print(json.dumps({"stage": exc.stage, "error": exc.category}))
    except ExternalRuntimeOperationBusyError:
        print('{"stage": "pilot", "error": "busy"}')
    except Exception:
        print('{"stage": "pilot", "error": "unavailable"}')
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
