"""One opt-in, read-only comparison. Run python -m healthcheck.garmin.personal_steps."""

import argparse
import hashlib
import json
from collections import defaultdict
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from healthcheck.chat_evidence import _read_session
from healthcheck.config import Settings
from healthcheck.garmin.completed_steps_read import (
    DISPLAY_ZONE,
    completion_boundary,
    read_completed_steps_window,
)
from healthcheck.garmin.observed_steps import (
    _calendar_date,
    _decode,
    _reject_constant,
    _unique_object,
)
from healthcheck.garmin.observed_steps_read import read_observed_steps_window
from healthcheck.garmin.personal_api import PersonalError, exchange_key, fetch_steps, set_key
from healthcheck.garmin.storage import ContentAddressedGarminPayloadStore
from healthcheck.runtime import resolve_runtime_paths


def _origin(row: dict, profile_field: str) -> tuple[str | None, int | None]:
    source = row.get("source")
    profile = row.get(profile_field)
    if source is not None and (not isinstance(source, str) or source.lower() != "garmin"):
        return "foreign_source", None
    if profile is not None and (type(profile) is not int or profile <= 0):
        return "invalid_profile", None
    return ("garmin" if source else None), profile


class _SummaryStore(ContentAddressedGarminPayloadStore):
    """Keep only origin hints from the exact originals already read by the bounded reader."""

    def __init__(self, profile: Path):
        super().__init__(profile / "artifacts")
        self.origins = {}

    def read(self, relative_storage_path, *, max_bytes=None):
        content = super().read(relative_storage_path, max_bytes=max_bytes)
        payload, _ = _decode(content)
        if payload is not None:
            self.origins[hashlib.sha256(content).hexdigest()] = _origin(payload, "userProfileId")
        return content


def _saved(profile: Path, source_id: str | None, days: tuple[date, ...], at: datetime):
    store = _SummaryStore(profile)
    with _read_session(profile) as session:
        completed = read_completed_steps_window(
            session,
            payload_store=store,
            source_id=source_id,
            start_date=days[0],
            end_date=days[-1],
            evaluated_at=at,
        )
        if not completed.search_complete:
            raise PersonalError("saved", "search_incomplete")
        if completed.source_identity is None or not completed.source_choices:
            raise PersonalError("saved", completed.reason or "source_not_evidenced")
        observed = read_observed_steps_window(
            session,
            source_id=completed.source_identity.source_id,
            start_date=days[0],
            end_date=days[-1],
        )
    return completed.cells, observed.cells, store.origins


def _count(row, method):
    fields = ("totalSteps",) if method == "steps" else ("movement", "steps", "value")
    for field in fields:
        if not isinstance(row, dict):
            return "invalid", None
        if field not in row:
            return "missing", None
        row = row[field]
        if row is None:
            return "null", None
    return ("value", row) if type(row) is int and row >= 0 else ("invalid", None)


def _rows(method, raw, days):
    try:
        items = json.loads(raw, object_pairs_hook=_unique_object, parse_constant=_reject_constant)
    except (ValueError, UnicodeError, RecursionError):
        items = None
    if method == "summaries":
        items = items.get("data") if isinstance(items, dict) else None
    if not isinstance(items, list):
        raise PersonalError(method, "invalid_response")

    grouped = defaultdict(set)
    incomplete = False
    profiles = set()
    for row in items:
        day = _calendar_date(row) if isinstance(row, dict) else None
        if day not in days:
            incomplete = True
            continue
        origin = _origin(row, "userProfilePk")
        if origin[1] is not None:
            profiles.add(origin[1])
        grouped[day].add((origin, _count(row, method)))

    counts = {}
    accounts = {}
    for day in days:
        values = grouped[day]
        origins = {origin for origin, _ in values}
        if not values:
            counts[day] = ("incomplete", None)
        elif len(origins) > 1 or len(profiles) > 1:
            counts[day] = ("identity_conflict", None)
        else:
            (source, accounts[day]), count = next(iter(values))
            if source not in (None, "garmin"):
                counts[day] = (source, None)
            elif len(values) > 1:
                counts[day] = ("ambiguous", None)
            else:
                counts[day] = count
    incomplete |= any(state != "value" for state, _ in counts.values())
    return counts, accounts, incomplete


def _difference(cell, state, value, profile, origins):
    if state != "value" or cell.state != "value":
        return "unavailable"
    for evidence in cell.evidence:
        # The completed reader can skip originals received before its first midnight.
        if evidence.content_hash not in origins:
            return "unverified_origin"
        source, old_profile = origins[evidence.content_hash]
        if source not in (None, "garmin") or (
            profile is not None and old_profile is not None and profile != old_profile
        ):
            return "identity_conflict"
    # No reviewed crosswalk from legacy userProfileId to userProfilePk.
    return "preliminary_match" if value == cell.value else "different"


def _now():
    return datetime.now(UTC)


def compare(profile: Path, source_id: str | None = None) -> dict:
    at = _now()
    today = at.astimezone(ZoneInfo(DISPLAY_ZONE)).date()
    days = tuple(today - timedelta(days=n) for n in range(7, 0, -1))
    try:
        completed, observed, origins = _saved(profile, source_id, days, at)
    except PersonalError:
        raise
    except Exception:
        raise PersonalError("saved", "read_failed") from None

    rows = {}
    for old, seen in zip(completed, observed, strict=True):
        rows[old.calendar_date.isoformat()] = {
            "saved_completed": {
                "state": old.state,
                "value": old.value,
                "received_at": old.latest_received_at,
            },
            "saved_observed": {"state": seen.state, "value": seen.value},
        }
    report = {
        "window": [days[0], days[-1]],
        "evaluated_at": at,
        "completion_zone": DISPLAY_ZONE,
        "account_binding": "unverified",
        "unit": "steps",
        "days": rows,
        "methods": {},
    }
    token = exchange_key(profile)
    for method in ("steps", "summaries"):
        result = report["methods"][method] = {}
        try:
            raw = fetch_steps(method, days[0], days[-1], token)
            received = _now()
            result["received_at"] = received
            counts, accounts, incomplete = _rows(method, raw, days)
        except PersonalError as exc:
            result["status"] = exc.category
            if method == "steps":
                report["methods"]["summaries"] = {"status": "not_requested"}
            break
        for old, seen in zip(completed, observed, strict=True):
            day = old.calendar_date
            state, value = counts[day]
            account = accounts.get(day)
            eligible = received >= completion_boundary(day)
            incomplete |= not eligible
            # A single Personal observation has no history. Never pool methods or invent receipts.
            rows[day.isoformat()][method] = {
                "state": state,
                "value": value,
                "vs_observed": _difference(seen, state, value, account, origins),
                "vs_completed": _difference(old, state, value, account, origins)
                if eligible
                else "before_boundary",
            }
        result["status"] = "partial" if incomplete else "ok"
    return report


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        # Never echo a key pasted as an unsupported command-line argument.
        self.exit(2, "Invalid arguments. Use --help. Enter keys only at the set-key prompt.\n")


def main(argv=None) -> int:
    parser = _Parser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--profile", type=Path, help="Local Health-Check data directory")
    sub = parser.add_subparsers(dest="action")
    setup = sub.add_parser(
        "set-key", allow_abbrev=False, help="Save a Personal API key using Windows DPAPI"
    )
    setup.add_argument("--replace", action="store_true", help="Replace an existing Personal key")
    check = sub.add_parser(
        "compare", allow_abbrev=False, help="Compare seven completed Moscow days, without import"
    )
    check.add_argument("--source-id", help="Exact saved Garmin source when more than one exists")
    args = parser.parse_args(argv)
    if args.action is None:
        parser.print_help()
        return 0
    try:
        settings = Settings(data_dir=args.profile) if args.profile else Settings()
        profile = resolve_runtime_paths(settings).root
        if args.action == "set-key":
            set_key(profile, replace=args.replace)
            print('{"key": "configured"}')
            return 0
        report = compare(profile, args.source_id)
        print(json.dumps(report, indent=2, default=lambda value: value.isoformat()))
        return int(any(m["status"] != "ok" for m in report["methods"].values()))
    except PersonalError as exc:
        print(json.dumps({"stage": exc.stage, "error": exc.category}))
    except Exception:
        print('{"stage": "comparison", "error": "unavailable"}')
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
