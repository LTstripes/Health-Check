"""Compact daily facts from one already frozen assistant packet. No second read."""

from datetime import date, timedelta


def daily_series(packet):
    sections = packet["sections"]
    request = packet["request"]
    start = date.fromisoformat(request["effective_range"]["start_date"])
    dates = [(start + timedelta(days=i)).isoformat() for i in range(request["days"])]
    index = {day: i for i, day in enumerate(dates)}
    series = []

    def add(
        provider,
        name,
        unit,
        rows,
        key="source_local_date",
        field="value",
        *,
        missing="missing",
        exclusions=(),
        complete=True,
    ):
        values = [None] * len(dates)
        states = [missing] * len(dates)
        seen = set()
        if not complete:
            rows, exclusions = (), ()
        for row in exclusions:
            if row.get(key) in index:
                states[index[row[key]]] = row.get("reason") or "excluded"
        for row in rows:
            day = row[key]
            if day not in index:
                continue
            i = index[day]
            if day in seen:
                values[i], states[i] = None, "multiple_candidates"
                continue
            seen.add(day)
            state = row.get("state", row.get("status", "value"))
            value = row.get(field)
            if field in {"body_battery_at_wake", "last_night_ms"}:
                # The step count and the weekly average are different fields.
                state = "value" if value is not None else "unavailable"
            elif row.get("eligible") is False or (
                name == "stress_daily_average" and state not in {"usable", "partial", "zero"}
            ):
                value = None
            if value is None:
                states[i] = (
                    row.get("reason")
                    or row.get("exclusion_basis")
                    or ("unavailable" if state == "value" else state)
                )
            else:
                values[i] = value
                states[i] = "partial" if row.get("partial") else state
                if row.get("role_uncertain"):
                    states[i] = ("partial_" if row.get("partial") else "") + "role_uncertain"
        series.append(
            {
                "provider": provider,
                "metric": name,
                "unit": unit,
                "complete": complete,
                "days_with_value": sum(v is not None for v in values) if complete else None,
                "values": values,
                "states": states,
            }
        )

    for provider, body in sections["sleep"]["providers"].items():
        window = body["source_range"]
        if body.get("selected_source_id") is None:
            continue
        rows = [p for s in (window or {}).get("series", []) for p in s["points"]]
        status = window.get("state") if window else "unavailable"
        complete = status in {"records", "no_records"}
        add(
            provider,
            "sleep_duration_asleep",
            "seconds",
            rows,
            "wake_date",
            missing="missing" if complete else status,
            complete=complete,
        )
    for provider, body in sections.get("rhr", {}).get("providers", {}).items():
        add(
            provider,
            body["metric_code"],
            body["unit"],
            body["observations"],
            exclusions=body["exclusions"],
            complete=body["missing_day_count"] is not None,
            missing="missing" if body["missing_day_count"] is not None else "search_incomplete",
        )
    for provider, body in sections.get("hrv", {}).get("providers", {}).items():
        add(provider, body["metric_code"], body["unit"], body["points"])
        if provider == "garmin":
            add(provider, "hrv_last_night", "ms", body["points"], field="last_night_ms")
    if body := sections.get("steps"):
        add(
            "garmin",
            "completed_steps",
            "count",
            body["cells"],
            "calendar_date",
            missing="uncompleted_day",
        )
        if request["sources"].get("body_battery") == request["sources"]["steps"]:
            add(
                "garmin",
                "body_battery_at_wake",
                "points",
                body["cells"],
                "calendar_date",
                "body_battery_at_wake",
                missing="uncompleted_day",
            )
    if body := sections.get("google_steps"):
        add("google", "observed_steps", "count", body["cells"], "calendar_date")
    if body := sections.get("body_battery"):
        add(
            "garmin",
            "body_battery_saved_maximum",
            "points",
            body["daily_maxima"],
            exclusions=body["exclusions"],
            complete=body["missing_day_count"] is not None,
            missing="missing" if body["missing_day_count"] is not None else "search_incomplete",
        )
    if body := sections.get("stress"):
        add("garmin", body["metric_code"], body["unit"], body["points"], "analytic_date")
    add(
        "owner",
        "weight_daily_median",
        "kg",
        sections["weight"]["daily_series"]["rows"],
        "observed_date",
        "median_kg",
    )
    return {
        "version": packet["assistant_details_version"],
        "dates": dates,
        "layout": "each_array_aligned_to_dates_in_source_calendar",
        "series": series,
    }
