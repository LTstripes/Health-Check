"""Opt-in Garmin daily comparison. Run python -m healthcheck.garmin.personal_daily."""

import json
import re
from collections import Counter, defaultdict
from datetime import UTC, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from sqlalchemy import select

from healthcheck.analytics.sleep_source_view import read_source_sleep_range
from healthcheck.chat_evidence import EvidenceError, _read_session
from healthcheck.combined_vitals import read_vitals
from healthcheck.config import Settings
from healthcheck.db.models import GarminSource
from healthcheck.garmin import personal_api as api
from healthcheck.garmin.body_battery_read import (
    MAX_RECORDS_PER_DAY,
    BodyBatteryQuery,
    read_body_battery_period,
)
from healthcheck.garmin.completed_steps_read import DISPLAY_ZONE, completion_boundary
from healthcheck.garmin.normalization import _sleep_milliseconds
from healthcheck.garmin.observed_steps import _calendar_date, _reject_constant, _unique_object
from healthcheck.garmin.personal_steps import _now, _origin, _Parser
from healthcheck.runtime import resolve_runtime_paths
from healthcheck.sleep_quality import duration_quality_reason

UNITS = {"sleep": "seconds", "hrv": "ms", "body_battery": "points", "rhr": "bpm"}
_BATTERY_GMT_WITHOUT_OFFSET = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{1,6}", re.ASCII)


def _cell(state, value=None, **detail):
    return {"state": state, "value": value, **detail}


def _maximum(value, count, times):
    return _cell(
        "value",
        value,
        sample_count=count,
        single_sample=count == 1,
        maximum_times_utc=sorted(times) if all(times) else None,
    )


def _saved(profile, source_id, start, end, at):
    rows = {name: {} for name in UNITS}
    with _read_session(profile) as session:
        query = select(GarminSource.id).where(GarminSource.provider_code == "garmin_connect")
        if source_id is not None:
            query = query.where(GarminSource.id == source_id)
        ids = session.scalars(query.limit(2)).all()
        if len(ids) != 1:
            raise api.PersonalError(
                "saved", "source_selection_required" if ids else "source_missing"
            )
        source = ids[0]
        sleep = read_source_sleep_range(
            session, provider="garmin", wake_date=end, days=7, source_id=source
        )
        battery = read_body_battery_period(session, BodyBatteryQuery(start, end, source, at))
        if sleep["state"] == "read_limit_exceeded" or not battery["search"]["complete"]:
            raise api.PersonalError("saved", "search_incomplete")
        for series in sleep["series"]:
            for point in series["points"]:
                rows["sleep"][point["wake_date"]] = _cell(
                    point["state"],
                    point["value"],
                    partial=point["partial"],
                    reason=point["reason"],
                    exclusions=Counter(item["reason"] for item in point["exclusions"]),
                )
        for day in battery["daily_maxima"]:
            rows["body_battery"][day["source_local_date"]] = _maximum(
                day["value"],
                day["eligible_sample_count"],
                [item["source_timestamp_utc"] for item in day["evidence"]],
            )

        def vitals(domain):
            return read_vitals(
                session, domain, start, end, at, end + timedelta(days=1), source, None, False
            )["providers"]["garmin"]

        for point in vitals("hrv")["points"]:
            state = point["state"]
            if state in ("value", "partial"):
                state = "value" if point["eligible"] else "excluded"
            rows["hrv"][point["source_local_date"]] = _cell(
                state, point["value"], partial=point["state"] == "partial"
            )
        rhr = vitals("rhr")
        if not rhr["search"]["complete"]:
            raise api.PersonalError("saved", "search_incomplete")
        for point in rhr["observations"]:
            rows["rhr"][point["source_local_date"]] = _cell(
                "value", point["value"], partial=point["record_status"] == "partial"
            )
        for method, packet in (("rhr", rhr), ("body_battery", battery)):
            for item in packet["exclusions"]:
                day = item["source_local_date"]
                if day:
                    rows[method].setdefault(day, _cell("excluded")).setdefault(
                        "exclusions", Counter()
                    )[item["reason"]] += 1
    return rows, sleep["wake_date_missing_count"]


def _field(row, key):
    if key not in row:
        return _cell("missing")
    number = row[key]
    if number is None:
        return _cell("null")
    if type(number) is not int or not 0 <= number < 2**31:
        return _cell("invalid")
    return _cell("value", number)


def _stamp(value, *, local=False):
    if type(value) is int:
        stamp = _sleep_milliseconds(value)
        return stamp.replace(tzinfo=None) if stamp and local else stamp
    if isinstance(value, str) and "T" in value:
        try:
            stamp = datetime.fromisoformat(value)
            if local:
                return stamp
            if stamp.tzinfo is not None:
                return stamp.astimezone(UTC)
        except (ValueError, OverflowError):
            pass
    return None


def _civil_bounds(day):
    # No civil offset (-12 through +14) can give this calendar date outside these UTC limits.
    midnight = datetime.combine(day, datetime.min.time(), UTC)
    return midnight - timedelta(hours=14), midnight + timedelta(days=1, hours=12)


def _compatible_clocks(local, gmt):
    offset = local.replace(tzinfo=UTC) - gmt
    return (
        timedelta(hours=-12) <= offset <= timedelta(hours=14)
        and not offset % timedelta(minutes=1)
        and (local.tzinfo is None or local.utcoffset() == offset)
    )


def _sleep(row, day):
    cell = _field(row, "sleepTimeSeconds")
    cell["bounds"] = "unverified"
    cell["wake_date"] = "unverified"
    if "id" in row and (type(row["id"]) is not int or row["id"] <= 0):
        return _cell("invalid_id")
    instants = []
    for end in ("Start", "End"):
        key = f"sleep{end}Timestamp"
        gmt = _stamp(row.get(key + "GMT"))
        local = _stamp(row.get(key + "Local"), local=True)
        if (
            row.get(key + "GMT") is not None
            and not gmt
            or row.get(key + "Local") is not None
            and not local
        ):
            return _cell("invalid_time")
        if local and gmt and not _compatible_clocks(local, gmt):
            return _cell("time_conflict")
        if gmt and end == "End":
            earliest, latest = _civil_bounds(day)
            if not earliest <= gmt < latest:
                return _cell("time_conflict")
        if local and end == "End":
            if local.date() != day:
                return _cell("wake_date_conflict")
            cell["wake_date"] = "checked"
        if gmt:
            instants.append(gmt)
    if len(instants) == 2 and cell["value"] is not None:
        span = (instants[1] - instants[0]).total_seconds()
        if span <= 0 or duration_quality_reason(cell["value"], session_seconds=span):
            return _cell("duration_conflict")
        cell["bounds"] = "checked"
    return cell


def _battery_window(row, day):
    midnight = datetime.combine(day, datetime.min.time(), UTC)
    earliest, latest = _civil_bounds(day)
    bounds = []
    for key, fallback in (("startTimestamp", earliest), ("endTimestamp", latest)):
        raw = row.get(key + "GMT")
        if isinstance(raw, str) and _BATTERY_GMT_WITHOUT_OFFSET.fullmatch(raw):
            raw += "Z"
        gmt = _stamp(raw)
        if key + "GMT" in row and gmt is None:
            return None
        if key + "Local" in row:
            local = _stamp(row[key + "Local"], local=True)
            if local is None:
                return None
            wall = local.replace(tzinfo=UTC)
            following = midnight + timedelta(days=1)
            if not (
                midnight <= wall < following
                if key == "startTimestamp"
                else midnight < wall <= following
            ):
                return None
            if gmt is None:
                if local.tzinfo is None:
                    return None
                gmt = local.astimezone(UTC)
            if not _compatible_clocks(local, gmt):
                return None
        bounds.append(gmt or fallback)
    start, end = bounds
    return (start, end) if earliest <= start < end <= latest else None


def _battery(row, day, at, coordinates=None):
    key = "bodyBatteryValuesArray"
    if key not in row or row[key] is None:
        return _cell("null" if key in row else "missing")
    samples = row[key]
    if not isinstance(samples, list):
        return _cell("invalid")
    if not samples:
        return _cell("empty")
    if len(samples) > MAX_RECORDS_PER_DAY:
        return _cell("search_incomplete")
    descriptors = row.get("bodyBatteryValueDescriptorDTOList")
    columns, indices = {}, set()
    if isinstance(descriptors, list):
        for descriptor in descriptors:
            if not isinstance(descriptor, dict):
                return _cell("invalid_descriptors")
            index = descriptor.get("bodyBatteryValueDescriptorIndex")
            name = descriptor.get("bodyBatteryValueDescriptorKey")
            if (
                type(index) is not int
                or index < 0
                or not isinstance(name, str)
                or not name
                or name in columns
                or index in indices
            ):
                return _cell("invalid_descriptors")
            columns[name] = index
            indices.add(index)
    if "timestamp" not in columns:
        return _cell("invalid_descriptors")
    clock, level = columns["timestamp"], columns.get("bodyBatteryLevel")
    last_index = max(indices)
    # A bad row cannot hide a later instant already attributed to another day.
    readings = {}
    error = None
    for sample in samples:
        if not isinstance(sample, list) or len(sample) <= clock:
            error = "incomplete_sample"
            continue
        stamp = _stamp(sample[clock])
        if stamp is None:
            error = "invalid_time"
            continue
        if coordinates is not None:
            coordinates[stamp].add(day)
        if level is None or len(sample) <= last_index:
            error = "invalid_descriptors" if level is None else "incomplete_sample"
            continue
        if stamp in readings:
            error = "ambiguous_sample_coordinates"
        readings[stamp] = sample[level]
    if day is None:
        return _cell("unassigned")
    if error:
        return _cell(error)
    window = _battery_window(row, day)
    if window is None:
        return _cell("invalid_window")
    values, rejected = {}, Counter()
    for stamp, value in readings.items():
        if not window[0] <= stamp < window[1]:
            return _cell("outside_window")
        if stamp > at:
            rejected["future"] += 1
        elif value is None:
            rejected["null"] += 1
        elif type(value) not in (int, float) or not 0 <= value <= 100:
            rejected["invalid"] += 1
        else:
            values[stamp] = value
    if not values:
        return _cell(
            next(iter(rejected)) if len(rejected) == 1 else "unavailable", exclusions=rejected
        )
    peak = max(values.values())
    times = [stamp.isoformat() for stamp, value in values.items() if value == peak]
    return dict(_maximum(peak, len(values), times), exclusions=rejected)


def _extra(method, row):
    # Presence only. Neither optional field can supply or replace the primary metric.
    if method == "hrv":
        baseline = row.get("baseline")
        absent = "missing" if "baseline" not in row else "null" if baseline is None else "invalid"
        return {
            "lastNightAvg": _field(row, "lastNightAvg")["state"],
            **{
                key: _field(baseline, key)["state"] if isinstance(baseline, dict) else absent
                for key in ("balancedLow", "balancedUpper")
            },
        }
    if method == "sleep":
        naps = row.get("dailyNapDTOS")
        state = "missing" if "dailyNapDTOS" not in row else "null" if naps is None else "invalid"
        if isinstance(naps, list):
            state = (
                Counter(
                    _field(nap, "napTimeSec")["state"] if isinstance(nap, dict) else "invalid"
                    for nap in naps
                )
                or "empty"
            )
        return {"napTimeSeconds": _field(row, "napTimeSeconds")["state"], "napTimeSec": state}
    return {}


def _requests(days):
    start, end = days[0], days[-1]
    window = f"?startDate={start}&endDate={end}"
    yield "sleep", days, "/sleep-service/sleep/dailySleepSummariesByDate" + window
    yield "hrv", days, f"/hrv-service/hrv/daily/{start}/{end}"
    yield "body_battery", days, "/wellness-service/wellness/bodyBattery/reports/daily" + window
    for day in days:
        yield "rhr", (day,), f"/wellness-service/wellness/dailyHeartRate?date={day}"


def _identity(row, profiles):
    for field in ("userProfilePK", "userProfilePk", "userProfileId"):
        source, account = _origin(row, field)
        if source not in (None, "garmin"):
            return source
        if account is not None:
            profiles.add(account)
    return None


def _rows(method, days, raw, received, profiles):
    try:
        body = json.loads(raw, object_pairs_hook=_unique_object, parse_constant=_reject_constant)
    except (ValueError, RecursionError):
        body = None
    parent_error = None
    if method == "hrv" and isinstance(body, dict):
        parent_error = _identity(body, profiles)
        items = body.get("hrvSummaries")
    elif method == "rhr" and isinstance(body, dict):
        items = [body]
    elif method in ("sleep", "body_battery"):
        items = body
    else:
        items = None
    if not isinstance(items, list):
        raise api.PersonalError(method, "invalid_response")

    grouped, sleep_ids = defaultdict(list), defaultdict(set)
    battery, coordinates = {}, defaultdict(set)
    errors = {}
    unassigned = 0
    for row in items:
        if not isinstance(row, dict):
            unassigned += 1
            continue
        error = _identity(row, profiles)
        calendar = row.get("calendarDate")
        if method == "rhr" and isinstance(calendar, dict):
            calendar = calendar.get("localDate")
        elif method == "body_battery":
            calendar = row.get("date")
        day = _calendar_date({"calendarDate": calendar})
        # A duplicate outside the requested interval can still disqualify a reported day.
        if method == "sleep" and type(row.get("id")) is int:
            sleep_ids[row["id"]].add(day)
        if method == "body_battery":
            # Unassigned rows can contradict an instant, never supply a daily value.
            owner = day if day in days else None
            battery[owner] = _battery(row, owner, received, coordinates)
        if day not in days:
            if method == "rhr":
                raise api.PersonalError(method, "missing_date" if day is None else "date_mismatch")
            unassigned += 1
            continue
        if error:
            errors[day] = error
        grouped[day].append(row)

    for owners in coordinates.values():
        if len(owners) > 1:
            for day in owners:
                if battery[day]["state"] == "value":
                    battery[day] = _cell("ambiguous_sample_coordinates")

    cells = {}
    for day in days:
        rows = grouped[day]
        if error := parent_error or errors.get(day):
            cells[day] = _cell(error)
        elif not rows:
            cells[day] = _cell("uncovered")
        else:
            row = rows[0]
            # Conflicting rows must never be coalesced using just the primary value.
            reused = (
                method == "sleep" and type(row.get("id")) is int and len(sleep_ids[row["id"]]) > 1
            )
            if reused or (
                len(rows) > 1 and len({json.dumps(item, sort_keys=True) for item in rows}) != 1
            ):
                cells[day] = _cell("ambiguous")
                continue
            if received < completion_boundary(day):
                cell = _cell("before_boundary")
            elif method == "body_battery":
                cell = battery[day]
            elif method == "sleep":
                cell = _sleep(row, day)
            else:
                cell = _field(row, "weeklyAvg" if method == "hrv" else "restingHeartRate")
            if method == "body_battery":
                cell["profile"] = "not_in_schema"
            else:
                account = body.get("userProfilePk") if method == "hrv" else row.get("userProfilePK")
                cell["profile"] = "present" if account is not None else "missing"
            if extra := _extra(method, row):
                cell["additional_fields"] = extra
            if len(rows) > 1:
                cell["duplicates"] = len(rows) - 1
            cells[day] = cell
    return cells, unassigned


def _difference(saved, personal, field):
    if saved["state"] != "value" or personal["state"] != "value":
        return "unavailable"
    if saved.get(field) is None or personal.get(field) is None:
        return "unavailable"
    return "preliminary_match" if saved[field] == personal[field] else "different"


def compare(profile: Path, source_id: str | None = None) -> dict:
    at = _now()
    today = at.astimezone(ZoneInfo(DISPLAY_ZONE)).date()
    days = tuple(today - timedelta(days=n) for n in range(7, 0, -1))
    try:
        saved, sleep_without_date = _saved(profile, source_id, days[0], days[-1], at)
    except api.PersonalError:
        raise
    except EvidenceError as exc:
        category = (
            "search_incomplete" if str(exc) == "hrv_selected_points_exceed_max" else "read_failed"
        )
        raise api.PersonalError("saved", category) from None
    except Exception:
        raise api.PersonalError("saved", "read_failed") from None

    calls = list(_requests(days))
    requests = [
        {"method": method, "window": [dates[0], dates[-1]], "status": "not_requested"}
        for method, dates, _ in calls
    ]
    rows = {
        str(day): {
            method: {
                "saved": saved[method].get(str(day), _cell("missing")),
                "personal": _cell("not_requested"),
                "comparison": "unavailable",
            }
            for method in UNITS
        }
        for day in days
    }
    report = {
        "window": [days[0], days[-1]],
        "evaluated_at": at,
        "completion_zone": DISPLAY_ZONE,
        "account_binding": "unverified",
        "saved_account": "not_exposed_by_readers",
        "saved_sleep_missing_wake_date_count": sleep_without_date,
        "acquisition_coverage": "unknown",
        "units": UNITS,
        "requests": requests,
        "days": rows,
    }
    try:
        token = api.exchange_key(profile)
    except api.PersonalError as exc:
        report["exchange"] = exc.category
        return report
    report["exchange"] = "ok"
    profiles = set()
    for (method, dates, path), request in zip(calls, requests, strict=True):
        try:
            raw = api._request(method, path, token)
            received = request["received_at"] = _now()
            cells, unassigned = _rows(method, dates, raw, received, profiles)
        except api.PersonalError as exc:
            request["status"] = exc.category
            for day in dates:
                rows[str(day)][method]["personal"] = _cell(exc.category)
            if "received_at" not in request:
                break
            continue
        if unassigned:
            request["unassigned"] = unassigned
        partial = unassigned or any(
            cell["state"] != "value" or cell.get("exclusions") for cell in cells.values()
        )
        request["status"] = "partial" if partial else "ok"
        for day, cell in cells.items():
            rows[str(day)][method]["personal"] = cell

    # An account conflict can first appear in the last response. Compare only after all reads.
    if len(profiles) > 1:
        report["account_binding"] = "identity_conflict"
        return report
    for daily in rows.values():
        for method, pair in daily.items():
            old, new = pair["saved"], pair["personal"]
            # The old weekly snapshot reader accepts arbitrary finite numbers.
            value = old["value"]
            if (
                method == "hrv"
                and old["state"] == "value"
                and value is not None
                and (
                    type(value) not in (int, float) or not 0 <= value < 2**31 or value != int(value)
                )
            ):
                old["incompatible_weekly_avg"] = True
                continue
            pair["comparison"] = _difference(old, new, "value")
            if method == "body_battery":
                for field in ("sample_count", "maximum_times_utc"):
                    pair[f"{field}_comparison"] = _difference(old, new, field)
    return report


def main(argv=None) -> int:
    parser = _Parser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--profile", type=Path, help="Local Health-Check data directory")
    sub = parser.add_subparsers(dest="action")
    check = sub.add_parser(
        "compare", allow_abbrev=False, help="Compare seven completed Moscow days"
    )
    check.add_argument("--source-id", help="Exact saved Garmin source when more than one exists")
    args = parser.parse_args(argv)
    if args.action is None:
        parser.print_help()
        return 0
    try:
        settings = Settings(data_dir=args.profile) if args.profile else Settings()
        report = compare(resolve_runtime_paths(settings).root, args.source_id)
        print(
            json.dumps(report, indent=2, default=lambda value: value.isoformat(), allow_nan=False)
        )
        return int(
            report["account_binding"] == "identity_conflict"
            or any(item["status"] != "ok" for item in report["requests"])
        )
    except api.PersonalError as exc:
        print(json.dumps({"stage": exc.stage, "error": exc.category}))
    except Exception:
        print('{"stage": "comparison", "error": "unavailable"}')
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
