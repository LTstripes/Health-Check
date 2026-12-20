"""Optional, bounded, saved-only comparisons. Never send event text to a report."""

import json
from collections import defaultdict
from datetime import date, timedelta
from math import isfinite
from statistics import median
from types import SimpleNamespace

from sqlalchemy.exc import SQLAlchemyError

from healthcheck.analytics.sleep_source_view import read_source_sleep_range
from healthcheck.chat_evidence import EvidenceError
from healthcheck.combined_movement import read_weight
from healthcheck.saved_sleep_analysis import (
    MIN_NIGHTS,
    analyze_saved_sleep,
    circular_local_clock,
    compare_context_night,
    pair_context_nights,
)
from healthcheck.web.sleep_context import read_sleep_context
from healthcheck.web.sleep_regularity import _complete_range, _source_input
from healthcheck.web.sleep_social_jetlag import travel_night_reasons

from .report import dt, duration, fmt, table

UNAVAILABLE = (
    EvidenceError,
    SQLAlchemyError,
    KeyError,
    TypeError,
    ValueError,
    OverflowError,
    OSError,
)


def _sleep_inputs(session, source, end):
    # An extra month covers reference nights and zone changes at the left edge.
    months = []
    for last in (end - timedelta(days=30), end):
        packet = read_source_sleep_range(
            session, provider="garmin", wake_date=last, days=30, source_id=source
        )
        if not _complete_range(packet, "garmin", 30, last):
            raise ValueError("incomplete sleep range")
        months.append(_source_input(packet, source))
    months[0]["source_range"]["days"].extend(months[1]["source_range"]["days"])
    sections = {"sleep": {"providers": {"garmin": months[0]}}}
    analyze_saved_sleep(
        sections,
        SimpleNamespace(include_sleep_regularity=False, include_context_recovery=False),
    )
    return sections["sleep_analysis_inputs"]


def _scatter(nights):
    result = circular_local_clock([n["start"]["clock_minutes"] for n in nights])
    minutes = result["circular_sd_minutes"]
    return "—" if minutes is None else fmt(minutes)


def _night_summary(nights, changes, end, history):
    start = str(end - timedelta(days=29))
    week = str(end - timedelta(days=6))
    prior = str(end - timedelta(days=13))
    groups = defaultdict(list)
    for night in nights:
        if night["wake_date"] >= start:
            groups[json.dumps(night["partition"], sort_keys=True)].append(night)
    lines = [
        "## Режим сна Garmin за 30 дней",
        "Каждая группа сохраняет один часовой пояс или смещение и один метод определения "
        "границ. Разброс начала сна рассчитан по круговой шкале для последних семи "
        "и предыдущих семи дней. Смена зоны и следующая ночь выделены отдельно. "
        "Это не доказательство поездки. Ночи со сменой зоны внутри сна исключены.",
    ]
    if not groups:
        return lines + ["Нет ночей с подтверждённой длительностью и местными границами."]
    rows = []
    for index, group in enumerate(groups.values(), 1):
        regular = [n for n in group if n["record_id"] not in changes]
        travel = [n for n in group if n["record_id"] in changes]
        first = [n for n in regular if prior <= n["wake_date"] < week]
        last = [n for n in regular if n["wake_date"] >= week]

        def typical(items):
            if len(items) < MIN_NIGHTS:
                return "—"
            return duration(median(history.days[n["wake_date"]]["sleep"] for n in items))

        zone = group[0]["partition"]["local_clock_regime"]
        label = str(index)
        if zone["kind"] == "explicit_fixed_offset":
            offset = zone["minutes"]
            sign = "+" if offset >= 0 else "−"
            label += f" · UTC{sign}{abs(offset) // 60:02d}:{abs(offset) % 60:02d}"
        rows.append(
            [
                label,
                len(first),
                _scatter(first),
                len(last),
                _scatter(last),
                len(regular),
                typical(regular),
                len(travel),
                typical(travel),
            ]
        )
    table(
        lines,
        [
            "Группа",
            "Прошлая, ночей",
            "Разброс, мин",
            "Эта, ночей",
            "Разброс, мин",
            "Обычные за 30 дней",
            "Медиана сна",
            "Смена зоны",
            "Медиана сна при смене",
        ],
        rows,
    )
    lines.append(
        f"Для каждого значения нужно хотя бы {MIN_NIGHTS} ночи. Прочерк означает нехватку "
        "наблюдений или неопределённый разброс. Смены зоны видны только по сохранённым ночам."
    )
    return lines


def _event_summary(inputs, verified, changes, context, end):
    if context["has_more"]:
        return ["События прочитаны не полностью. Сравнение пропущено."]
    # Resolve the first night BEFORE dropping unverified and travelling nights.
    # Otherwise an earlier excluded night could incorrectly shift a pair forward.
    pairs, _ = pair_context_nights(inputs["nights"], context)
    paired = {p["record_id"] for p in pairs}
    ordinary = [n for n in verified if n["record_id"] not in changes]
    start = str(end - timedelta(days=6))
    rows = []
    for night in ordinary:
        if night["wake_date"] >= start and night["record_id"] in paired:
            result = compare_context_night(night, ordinary, pairs)
            delta = result["duration_delta_minutes"]
            rows.append(
                [
                    dt(date.fromisoformat(night["wake_date"])),
                    result["duration_reference_n"],
                    "—" if delta is None else fmt(delta, 1, sign=True),
                ]
            )
    lines = [
        "## События и сон за неделю",
        "Для события с точным временем берётся первая пригодная ночь Garmin в пределах "
        "24 часов после окончания события. Несколько событий одной ночи дают одну строку. "
        "Ночи смены зоны и следующие за ними исключены. Сравнение с медианой минимум "
        "семи сопоставимых ночей без привязанного события за предыдущие 28 дней. "
        "Отсутствие записи не исключает события.",
    ]
    if rows:
        table(lines, ["Дата пробуждения", "Ночей для сравнения", "Разница сна, мин"], rows)
    else:
        lines.append("Нет подходящих пар за неделю.")
    return lines


def _weight_rows(packet, history, start, end):
    status = packet["derived_results"]["canonical"]
    if not (status["available"] and status["fresh"]) or status["stale"]:
        raise ValueError("unverified weight selection")
    raw = {
        r["evidence_id"]: r
        for r in packet["measured_facts"]["rows"]
        if r["canonical_selected"] is True
    }
    rows = []
    previous = None
    skipped = 0
    for point in sorted(packet["daily_series"]["rows"], key=lambda p: p["observed_date"]):
        day = date.fromisoformat(point["observed_date"])
        if not start <= day <= end:
            continue
        ids = point["evidence_ids"]
        signatures = set()
        for key in ids:
            fact = raw.get(key)
            if not fact or fact["observed_date"] != str(day):
                signatures.clear()
                break
            item = fact["provenance"]
            method = tuple(
                item.get(field)
                for field in (
                    "provider_code",
                    "device_code",
                    "compatibility_group",
                    "algorithm_code",
                    "algorithm_version",
                    "input_method",
                )
            )
            if not all(method[:3]):
                signatures.clear()
                break
            signatures.add((fact.get("source_id"), *method))
        kg = point["median_kg"]
        if (
            len(signatures) != 1
            or len(set(ids)) != len(ids)
            or len(ids) != point["observation_count"]
            or not isfinite(kg)
            or kg <= 0
        ):
            previous = None
            skipped += 1
            continue
        signature = next(iter(signatures))
        same = previous and previous[0] == signature
        sleep = history.days.get(str(day), {}).get("sleep")
        steps = history.days.get(str(day - timedelta(days=1)), {}).get("steps")
        rows.append(
            [
                dt(day),
                fmt(kg, 2),
                fmt(kg - previous[1], 2, sign=True) if same else "—",
                duration(sleep) if sleep is not None else "—",
                fmt(steps, 0) if steps is not None else "—",
            ]
        )
        previous = (signature, kg)
    return rows, skipped


def _weight_summary(packet, history, start, end):
    rows, skipped = _weight_rows(packet, history, start, end)
    lines = [
        "## Измерения веса за 30 дней",
        f"Дат с дневной медианой — {len(rows)}. Исключено несопоставимых дат — {skipped}. "
        "Разница указана с предыдущей показанной датой одного метода без заполнения "
        "пропусков. При смене метода или исключении даты отсчёт начинается заново. "
        "Сопоставление календарное. Для Garmin берём ночь "
        "с пробуждением в дату взвешивания и шаги за предыдущий календарный день.",
    ]
    if rows:
        table(lines, ["Дата", "Вес, кг", "Разница, кг", "Сон Garmin", "Шаги накануне"], rows)
    if not any(row[2] != "—" for row in rows):
        lines.append("Недостаточно сопоставимых дат для изменения веса.")
    return lines


def describe(session, profile, source, clock, end, history):
    lines = []
    try:
        inputs = _sleep_inputs(session, source, end)
        verified = [
            n
            for n in inputs["nights"]
            if (
                history.sleep_records.get(n["wake_date"]) == n["record_id"]
                and "sleep" in history.days.get(n["wake_date"], {})
            )
        ]
        changes = travel_night_reasons(inputs)
        lines.extend(_night_summary(verified, changes, end, history))
    except UNAVAILABLE:
        lines.append("Регулярность и привязка событий недоступны для этого источника.")
    else:
        try:
            context = read_sleep_context(session, start=end - timedelta(days=6), end=end)
            lines.extend(_event_summary(inputs, verified, changes, context, end))
        except UNAVAILABLE:
            lines.append("Сравнение событий со сном недоступно.")
    try:
        start = end - timedelta(days=29)
        packet = read_weight(
            session, start, end, "durable_owner_runtime", clock, end + timedelta(days=1), profile
        )
        lines.extend(_weight_summary(packet, history, start, end))
    except UNAVAILABLE:
        lines.append("Сопоставимые измерения веса недоступны.")
    return lines
