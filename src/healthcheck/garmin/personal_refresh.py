"""Collect the five configured Garmin Personal Test streams in one locked session."""

import json
from datetime import timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from healthcheck.external_runtime_lock import (
    ExternalRuntimeOperationBusyError,
    ExternalRuntimeOperationLock,
)
from healthcheck.garmin import personal_api as api
from healthcheck.garmin import personal_daily_pilot as daily
from healthcheck.garmin import personal_steps_pilot as steps
from healthcheck.garmin import personal_vitals_pilot as vitals
from healthcheck.garmin.completed_steps_read import DISPLAY_ZONE
from healthcheck.garmin.personal_api import PersonalError
from healthcheck.garmin.personal_steps import _now, _Parser


def _configured(profile, at):
    # Validate all files and one common binding before the first exchange or write.
    binding = steps._load(profile / steps.STATE)
    groups = []
    for filename, streams in ((vitals.STATE, vitals.STREAMS), (vitals.SPO2_STATE, vitals.OXYGEN)):
        path = profile / filename
        if path.resolve() != path or (path.exists() and path.stat().st_nlink != 1):
            raise PersonalError("profile", "unsafe_path")
        group = vitals._load(path, streams)
        if binding is None or group is None:
            raise PersonalError("pilot", "not_configured")
        vitals._check_binding(binding, group)
        groups.append((path, group, streams))
    if not binding.enabled or not all(group.enabled for _, group, _ in groups):
        raise PersonalError("pilot", "disabled")
    if steps._binding(profile, binding.source_id, binding.anchor_end, at) != binding.profile_pk:
        raise PersonalError("saved", "identity_conflict")
    return binding, groups


def _coverage(stream, days):
    rejected = getattr(stream, "rejected_days", {})
    saved = [stream.days[d][-1] for d in days if d in stream.days and d not in rejected]
    return {
        "last_success_at": stream.last_success_at,
        "saved_days": len(saved),
        "confirmed_days": sum(v.received_at == stream.last_success_at for v in saved),
        "with_data": sum(type(v.value) is int or v.value.has_data() for v in saved),
        "rejected_days": [day for day in days if day in rejected],
    }


def _collect(profile, binding, groups, days, at, daily_summary):
    token = steps._exchange(profile)
    try:
        result = steps._import(
            profile, binding, days[-1], at, token=token, daily_summary=daily_summary,
        )
        out = {"steps": {"status": "ok", "changed_days": result["changed_days"]}}
    except PersonalError as exc:
        if exc.category == "identity_conflict":
            raise
        out = {"steps": {"status": "error", "stage": exc.stage, "error": exc.category}}

    for path, group, streams in groups:
        report = vitals._import(
            profile, group, days, at, path, streams, token=token,
            steps_verified=out["steps"]["status"] == "ok",
        )
        out.update(report["streams"])
    return out


def _run(profile, action, *, include_daily=False):
    at = _now()
    end = at.astimezone(ZoneInfo(DISPLAY_ZONE)).date() - timedelta(days=1)
    days = steps._week(end)
    binding, groups = _configured(profile, at)
    with api.refresh_budget() as budget:
        report = {"window": [days[0], end], "status": "saved"}
        results = {}
        daily_summary = {} if include_daily and action == "import" else None
        if action == "import":
            try:
                results = _collect(profile, binding, groups, days, at, daily_summary)
                states = {row["status"] for row in results.values()}
                report["status"] = (
                    "ok" if states == {"ok"} else "failed" if states == {"error"} else "partial"
                )
            except PersonalError as exc:
                report.update(status="failed", stage=exc.stage, error=exc.category)
                if daily_summary:
                    daily_summary.clear()
        if include_daily:
            if any(row.get("error") == "identity_conflict" for row in results.values()):
                daily_summary = {}
            report["daily"] = daily.report(profile, binding, days, daily_summary)
        streams = {"steps": binding}
        for _, group, _ in groups:
            streams.update(group.streams)
        report["streams"] = {
            name: results.get(name, {}) | _coverage(stream, days)
            for name, stream in streams.items()
        }
        report.update(requests=budget.requests, retries=budget.retries)
        return report


def main(argv=None) -> int:
    parser = _Parser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--profile", type=Path, required=True, help="Absolute Test profile path")
    parser.add_argument("action", choices=("import", "status"))
    parser.add_argument("--daily", action="store_true", help="Include Test daily summary fields")
    args = parser.parse_args(argv)
    try:
        paths = steps._paths(args.profile)
        with ExternalRuntimeOperationLock(paths, allow_reentrant=False):
            report = _run(paths.root, args.action, include_daily=args.daily)
    except PersonalError as exc:
        report = {"status": "failed", "stage": exc.stage, "error": exc.category}
    except ExternalRuntimeOperationBusyError:
        report = {"status": "failed", "stage": "pilot", "error": "busy"}
    except Exception:
        report = {"status": "failed", "stage": "pilot", "error": "unavailable"}
    print(json.dumps(report, default=lambda value: value.isoformat(), allow_nan=False))
    return int(report["status"] in ("partial", "failed"))


if __name__ == "__main__":
    raise SystemExit(main())
