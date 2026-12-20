"""Opt-in read-only comparison of saved and Personal Garmin nightly summaries."""

import json
from collections import Counter
from datetime import date, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from sqlalchemy import select

from healthcheck.analytics.sleep_source_view import (
    read_source_sleep_range,
    resolve_source_sleep_point,
)
from healthcheck.chat_evidence import _read_session
from healthcheck.config import Settings
from healthcheck.db.models import GarminSource
from healthcheck.garmin import personal_api as api
from healthcheck.garmin.completed_steps_read import DISPLAY_ZONE, completion_boundary
from healthcheck.garmin.observed_steps import _calendar_date, _reject_constant, _unique_object
from healthcheck.garmin.personal_activities import _compare_fields, _number, _valid_id
from healthcheck.garmin.personal_api import PersonalError
from healthcheck.garmin.personal_daily import _identity, _sleep, _stamp
from healthcheck.garmin.personal_steps import _now, _Parser
from healthcheck.garmin.sleep_original import read_selected_original
from healthcheck.runtime import resolve_runtime_paths

PATH = "/sleep-service/sleep/dailySleepSummariesByDate"
SECONDS = (
    "sleepTimeSeconds", "deepSleepSeconds", "lightSleepSeconds", "remSleepSeconds",
    "awakeSleepSeconds", "unmeasurableSleepSeconds", "napTimeSeconds",
)
RESPIRATION = ("averageRespirationValue", "lowestRespirationValue", "highestRespirationValue")
NEED = ("sleepNeed", "nextSleepNeed")


def _check_account(row, accounts, stage):
    for obj in (row, *(row.get(name) for name in NEED)):
        if isinstance(obj, dict):
            error = _identity(obj, accounts)
            if error or len(accounts) > 1:
                raise PersonalError(stage, error or "identity_conflict")


def _saved(profile, source_id, end, accounts):
    with _read_session(profile) as session:
        query = select(GarminSource.id).where(GarminSource.provider_code == "garmin_connect")
        if source_id is not None:
            query = query.where(GarminSource.id == source_id)
        ids = session.scalars(query.limit(2)).all()
        if len(ids) != 1:
            raise PersonalError("saved", "source_selection_required" if ids else "source_missing")
        source = ids[0]
        sleep = read_source_sleep_range(
            session, provider="garmin", wake_date=end, days=7, source_id=source
        )
        if sleep["state"] == "read_limit_exceeded":
            raise PersonalError("saved", "search_incomplete")
        rows, states = {}, {}
        for night in sleep["days"]:
            if not night["sources"]:
                continue
            day = date.fromisoformat(night["wake_date"])
            selected, = night["sources"]
            point = resolve_source_sleep_point(selected, provider="garmin")
            states[day] = "ambiguous" if selected["ambiguous"] else point["state"]
            if states[day] != "value":
                continue
            original = read_selected_original(session, profile, point, source_id=source, day=day)
            if original is None:
                raise PersonalError("saved", "invalid_original")
            rows[day] = original["dailySleepDTO"]
            _check_account(original, accounts, "saved")
            _check_account(rows[day], accounts, "saved")
        return rows, states, sleep["wake_date_missing_count"]


def _personal(raw, days, accounts):
    try:
        items = json.loads(raw, object_pairs_hook=_unique_object, parse_constant=_reject_constant)
    except (ValueError, RecursionError):
        items = None
    if not isinstance(items, list):
        raise PersonalError("sleep", "invalid_response")
    rows, versions = {}, {}
    for row in items:
        if not isinstance(row, dict) or (day := _calendar_date(row)) not in days:
            raise PersonalError("sleep", "unexpected_date")
        _check_account(row, accounts, "sleep")
        version = json.dumps(row, sort_keys=True)
        if day in versions and versions[day] != version:
            raise PersonalError("sleep", "ambiguous")
        versions[day] = version
        rows[day] = row
    return rows, len(items) - len(rows)


def _field(row, path, day):
    obj = row
    for key in path.split("."):
        if not isinstance(obj, dict):
            return "invalid", None
        if key not in obj:
            return "missing", None
        obj = obj[key]
        if obj is None:
            return "null", None

    if path == "id":
        valid = _valid_id(obj)
    elif path in RESPIRATION:
        return _number(obj)
    elif path == "breathingDisruptionSeverity":
        valid = isinstance(obj, str) and obj.strip()
    elif "Timestamp" in path:
        local = path.endswith("Local")
        obj = _stamp(obj, local=local)
        if local and obj is not None:
            obj = obj.replace(tzinfo=None)
        valid = obj is not None
    elif path.endswith(".actual"):
        block = path.split(".")[0]
        expected = day if block == "sleepNeed" else day + timedelta(days=1)
        valid = type(obj) is int and 0 < obj < 2**31 and _calendar_date(row[block]) == expected
    else:
        valid = type(obj) is int and 0 <= obj < 2**31
        if path == "sleepScores.overall.value":
            valid = valid and obj <= 100
    return ("value", obj) if valid else ("invalid", None)


def _fields(row, day):
    keys = (
        *SECONDS, *RESPIRATION, "breathingDisruptionSeverity", "sleepScores.overall.value",
        "sleepStartTimestampGMT", "sleepEndTimestampGMT",
        "sleepStartTimestampLocal", "sleepEndTimestampLocal",
        "sleepNeed.actual", "nextSleepNeed.actual",
    )
    return {key: _field(row, key, day) for key in keys}


def _night(day, saved, personal, saved_state):
    result = {"saved": saved_state, "personal": "uncovered"}
    if saved is not None:
        result["saved"] = _sleep(saved, day)["state"]
    if personal is not None:
        result["personal"] = _sleep(personal, day)["state"]
    if saved is None or personal is None:
        return result
    result["identity"] = _compare_fields(
        {"id": _field(saved, "id", day)}, {"id": _field(personal, "id", day)}
    )["id"]
    if (
        result["identity"]["comparison"] == "preliminary_match"
        and result["saved"] == result["personal"] == "value"
    ):
        result["fields"] = _compare_fields(_fields(saved, day), _fields(personal, day))
    return result


def compare(profile: Path, source_id: str | None = None) -> dict:
    today = _now().astimezone(ZoneInfo(DISPLAY_ZONE)).date()
    days = tuple(today - timedelta(days=n) for n in range(7, 0, -1))
    accounts = set()
    try:
        saved, states, undated = _saved(profile, source_id, days[-1], accounts)
    except PersonalError:
        raise
    except Exception:
        raise PersonalError("saved", "read_failed") from None

    token = api.exchange_key(profile)
    raw = api._request("sleep", f"{PATH}?startDate={days[0]}&endDate={days[-1]}", token)
    if _now() < completion_boundary(days[-1]):
        raise PersonalError("sleep", "before_boundary")
    personal, repeats = _personal(raw, days, accounts)
    # An ID may recur across channels for one date only, even after a late edit.
    owners = {}
    for rows in (saved, personal):
        for day, row in rows.items():
            key = row.get("id")
            if _valid_id(key) and owners.setdefault(key, day) != day:
                raise PersonalError("sleep", "reused_night_id")

    nights = {
        str(day): _night(day, saved.get(day), personal.get(day), states.get(day, "no_records"))
        for day in days
    }
    counts = Counter(
        field["comparison"] for night in nights.values()
        for field in night.get("fields", {}).values()
    )
    if any(n.get("identity", {}).get("comparison") == "different" for n in nights.values()):
        status = "night_conflict"
    elif undated or any("fields" not in night for night in nights.values()):
        status = "incomplete"
    else:
        status = "compared"
    return {
        "status": status, "account_binding": "unverified", "days": nights,
        "saved_missing_wake_date": undated, "repeats": repeats, "field_counts": counts,
    }


def main(argv=None) -> int:
    parser = _Parser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--profile", type=Path, help="Local Health-Check data directory")
    check = parser.add_subparsers(dest="action").add_parser("compare", allow_abbrev=False)
    check.add_argument("--source-id", help="Exact saved Garmin source")
    args = parser.parse_args(argv)
    if not args.action:
        parser.print_help()
        return 0
    try:
        settings = Settings(data_dir=args.profile) if args.profile else Settings()
        report = compare(resolve_runtime_paths(settings).root, args.source_id)
        print(json.dumps(report, indent=2))
        return int(report["status"] != "compared")
    except PersonalError as exc:
        print(json.dumps({"stage": exc.stage, "error": exc.category}))
    except Exception:
        print('{"stage": "comparison", "error": "unavailable"}')
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
